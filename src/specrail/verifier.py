"""Evaluate candidate scope, focused checks, regressions and checkpoint controls."""

from __future__ import annotations

import ast
import shlex
import shutil
import time
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Literal

from specrail.config import ProjectConfig, context_limits
from specrail.docker_runner import CheckRunner as CheckRunner
from specrail.docker_runner import DockerRunner as DockerRunner
from specrail.docker_runner import InfrastructureError as InfrastructureError
from specrail.docker_runner import PytestRunner as PytestRunner
from specrail.docker_runner import RunnerResult as RunnerResult
from specrail.docker_runner import parse_report as parse_report
from specrail.docker_runner import pytest_args as pytest_args
from specrail.docker_runner import snapshot_commit as snapshot_commit
from specrail.docker_runner import snapshot_worktree as snapshot_worktree
from specrail.events import EventKind, emit_event, summarize_report
from specrail.schemas import (
    GateResult,
    PauseReason,
    Step,
    VerificationReport,
)
from specrail.tools import _clip, report_failures
from specrail.workspace import Workspace, resolve_inside, sha256_file

Stage = Literal["scope", "syntax", "focused", "regression", "checks", "timeout", "complete"]


def focused_selectors(step: Step) -> list[str]:
    return [*step.existing_tests, *(m.path for m in step.new_tests)]


def module_cases(report: VerificationReport, module: str) -> list[str]:
    return [node for node in report.collected if node.split("::", 1)[0] == module]


class Verifier:
    """VerifierProtocol. One instance per project; one container at a time."""

    def __init__(
        self,
        config: ProjectConfig,
        *,
        runner: PytestRunner | None = None,
        workspace: Workspace | None = None,
    ) -> None:
        self.config = config
        self._limits = context_limits(config.inference.context_window)
        self.runner: PytestRunner = runner or DockerRunner(config.docker)
        self.workspace = workspace or Workspace(config)

    async def kill_active_container(self) -> None:
        await self.runner.kill()

    async def _run_snapshot(
        self, worktree: Path, nodeids: Sequence[str]
    ) -> tuple[RunnerResult, Path]:
        snapshot = await snapshot_worktree(self.workspace, worktree)
        try:
            return await self.runner.run(snapshot, nodeids), snapshot
        except BaseException:
            shutil.rmtree(snapshot, ignore_errors=True)
            raise

    async def _run(self, worktree: Path, nodeids: Sequence[str]) -> RunnerResult:
        result, snapshot = await self._run_snapshot(worktree, nodeids)
        shutil.rmtree(snapshot, ignore_errors=True)
        return result

    async def run_baseline(self, worktree: Path) -> VerificationReport:
        """Full suite at the base commit. Nonzero exit or zero cases means blocked."""
        return (await self._run(worktree, [])).as_report()

    async def run_pre_edit(self, worktree: Path, step: Step) -> VerificationReport:
        """Selected checks on the checkpoint with this step's tests materialized."""
        return (await self._run(worktree, focused_selectors(step))).as_report()

    async def run_checks(self, worktree: Path) -> str | None:
        """Run configured docker.check_commands on ``worktree``; return failure summary or None."""
        commands = self.config.docker.check_commands
        if not commands:
            return None
        snapshot = await snapshot_worktree(self.workspace, worktree)
        try:
            failure, crashed = await self._run_check_commands(
                snapshot, worktree, step=None, last_checkpoint_commit=None
            )
            return crashed.summary if crashed is not None else failure
        finally:
            shutil.rmtree(snapshot, ignore_errors=True)

    async def run_gate(
        self,
        worktree: Path,
        step: Step,
        protected_hashes: dict[str, str],
        baseline_passed: frozenset[str],
        accepted_mandatory: frozenset[str],
        last_checkpoint_commit: str,
    ) -> GateResult:
        try:
            return await self._gate(
                worktree,
                step,
                protected_hashes,
                baseline_passed,
                accepted_mandatory,
                last_checkpoint_commit,
            )
        except InfrastructureError as exc:
            return GateResult(
                outcome="infra_error",
                stage="timeout",
                summary=str(exc),
                pause_reason=PauseReason.INFRA_UNAVAILABLE,
            )

    async def _gate(
        self,
        worktree: Path,
        step: Step,
        protected_hashes: dict[str, str],
        baseline_passed: frozenset[str],
        accepted_mandatory: frozenset[str],
        last_checkpoint_commit: str,
    ) -> GateResult:
        # Stage 1: scope, integrity and syntax.
        emit_event(EventKind.VERIFY_STAGE, stage="scope", status="started")
        rejection, sources = await self._inspect(worktree, step, protected_hashes)
        if rejection is not None:
            status = "failed" if rejection.outcome == "failed" else rejection.outcome
            emit_event(
                EventKind.VERIFY_STAGE,
                stage=rejection.stage,
                status=status,
                summary=rejection.summary,
            )
            return rejection
        emit_event(EventKind.VERIFY_STAGE, stage="scope", status="passed", changed_paths=sources)
        tested = {rel: sha256_file(worktree / rel) for rel in sources if (worktree / rel).is_file()}

        # Stage 2: focused checks.
        focused_ids = focused_selectors(step)
        emit_event(
            EventKind.VERIFY_STAGE,
            stage="focused",
            status="started",
            selectors=focused_ids,
        )
        t0 = time.monotonic()
        run, snapshot = await self._run_snapshot(worktree, focused_ids)
        try:
            if run.crashed:
                reason = "timed out" if run.timed_out else f"crashed (exit {run.returncode})"
                emit_event(EventKind.VERIFY_STAGE, stage="control", status="started", reason=reason)
                control_result = await self._control(
                    worktree, step, focused_ids, snapshot, last_checkpoint_commit, "focused", run
                )
                emit_event(
                    EventKind.VERIFY_STAGE,
                    stage="control",
                    status=control_result.outcome,
                    summary=control_result.summary,
                )
                return control_result
            focused = run.as_report()
            mandatory = frozenset(step.existing_tests).union(
                *(module_cases(focused, m.path) for m in step.new_tests)
            )
            emit_event(
                EventKind.TEST_SUMMARY,
                **summarize_report(
                    "focused",
                    focused,
                    mandatory=mandatory,
                    duration_s=time.monotonic() - t0,
                ),
            )
            failure = self._focused_failure(
                focused,
                step,
                mandatory,
                limit=self._limits.failure_report_chars,
                case_limit=self._limits.failure_case_chars,
            )
            if failure:
                emit_event(
                    EventKind.VERIFY_STAGE,
                    stage="focused",
                    status="failed",
                    summary=failure.splitlines()[0],
                )
                return GateResult(
                    outcome="failed",
                    stage="focused",
                    summary=failure,
                    focused=focused,
                    mandatory_ids=mandatory,
                )
            emit_event(
                EventKind.VERIFY_STAGE,
                stage="focused",
                status="passed",
                passed=len(mandatory),
            )

            # Stage 3: full regression suite on the identical snapshot.
            emit_event(EventKind.VERIFY_STAGE, stage="regression", status="started")
            t1 = time.monotonic()
            run = await self.runner.run(snapshot, [])
            if run.crashed:
                reason = "timed out" if run.timed_out else f"crashed (exit {run.returncode})"
                emit_event(EventKind.VERIFY_STAGE, stage="control", status="started", reason=reason)
                control_result = await self._control(
                    worktree, step, [], snapshot, last_checkpoint_commit, "regression", run
                )
                emit_event(
                    EventKind.VERIFY_STAGE,
                    stage="control",
                    status=control_result.outcome,
                    summary=control_result.summary,
                )
                return control_result
            regression = run.as_report()
            emit_event(
                EventKind.TEST_SUMMARY,
                **summarize_report(
                    "regression",
                    regression,
                    duration_s=time.monotonic() - t1,
                ),
            )
            failure = self._regression_failure(
                regression,
                mandatory,
                baseline_passed,
                accepted_mandatory,
                limit=self._limits.failure_report_chars,
                case_limit=self._limits.failure_case_chars,
            )
            if failure:
                emit_event(
                    EventKind.VERIFY_STAGE,
                    stage="regression",
                    status="failed",
                    summary=failure.splitlines()[0],
                )
                return GateResult(
                    outcome="failed",
                    stage="regression",
                    summary=failure,
                    focused=focused,
                    regression=regression,
                    mandatory_ids=mandatory,
                )
            emit_event(
                EventKind.VERIFY_STAGE,
                stage="regression",
                status="passed",
                passed=len(regression.passed_ids),
            )

            # Stage 4: optional trusted project quality checks on the identical snapshot.
            if self.config.docker.check_commands:
                emit_event(
                    EventKind.VERIFY_STAGE,
                    stage="checks",
                    status="started",
                    commands=[shlex.join(cmd) for cmd in self.config.docker.check_commands],
                )
                check_failure, control_gate = await self._run_check_commands(
                    snapshot,
                    worktree,
                    step=step,
                    last_checkpoint_commit=last_checkpoint_commit,
                )
                if control_gate is not None:
                    emit_event(
                        EventKind.VERIFY_STAGE,
                        stage="control",
                        status=control_gate.outcome,
                        summary=control_gate.summary,
                    )
                    return control_gate
                if check_failure:
                    emit_event(
                        EventKind.VERIFY_STAGE,
                        stage="checks",
                        status="failed",
                        summary=check_failure.splitlines()[0],
                    )
                    return GateResult(
                        outcome="failed",
                        stage="checks",
                        summary=check_failure,
                        focused=focused,
                        regression=regression,
                        mandatory_ids=mandatory,
                    )
                emit_event(
                    EventKind.VERIFY_STAGE,
                    stage="checks",
                    status="passed",
                    commands=len(self.config.docker.check_commands),
                )
        finally:
            shutil.rmtree(snapshot, ignore_errors=True)

        # Stage 4 precondition: nothing changed while the tests ran.
        if await self.workspace.snapshot_protected_hashes(worktree) != protected_hashes:
            emit_event(
                EventKind.VERIFY_STAGE,
                stage="scope",
                status="failed",
                summary="Protected files changed during verification",
            )
            return GateResult(
                outcome="failed",
                stage="scope",
                summary="Protected files changed during verification",
            )
        now = {rel: sha256_file(worktree / rel) for rel in sources if (worktree / rel).is_file()}
        if now != tested:
            emit_event(
                EventKind.VERIFY_STAGE,
                stage="scope",
                status="failed",
                summary="Source changed during verification; verify again",
            )
            return GateResult(
                outcome="failed",
                stage="scope",
                summary="Source changed during verification; verify again",
            )
        emit_event(
            EventKind.VERIFY_STAGE,
            stage="complete",
            status="passed",
            mandatory=len(mandatory),
            total_passed=len(regression.passed_ids),
        )
        return GateResult(
            outcome="passed",
            stage="complete",
            summary=f"{len(mandatory)} mandatory and {len(regression.passed_ids)} total cases passed; changed: {', '.join(sources)}",
            focused=focused,
            regression=regression,
            mandatory_ids=mandatory,
        )

    async def _inspect(
        self, worktree: Path, step: Step, protected_hashes: dict[str, str]
    ) -> tuple[GateResult | None, list[str]]:
        """Stage 1. Returns a rejection, or None and the changed source paths."""

        def fail(stage: Stage, summary: str) -> GateResult:
            return GateResult(outcome="failed", stage=stage, summary=summary)

        changed = await self.workspace.changed_paths(worktree)
        writes = {w.path for w in step.writes}
        tests = {t.path for t in step.new_tests}
        outside = [p for p in changed if p not in writes and p not in tests]
        if outside:
            return fail(
                "scope", f"Changes outside this step's permissions: {', '.join(outside)}"
            ), []
        sources = [p for p in changed if p in writes]
        if not sources:
            return GateResult(
                outcome="no_change",
                stage="scope",
                summary="No source changes relative to the checkpoint",
            ), []
        current = await self.workspace.snapshot_protected_hashes(worktree)
        if current != protected_hashes:
            altered = sorted(
                p
                for p in set(current) | set(protected_hashes)
                if current.get(p) != protected_hashes.get(p)
            )
            return fail(
                "scope",
                f"Protected files differ from their recorded contents: {', '.join(altered)}",
            ), sources
        for rel in sources:
            target = resolve_inside(worktree, rel)
            if not target.is_file():
                return fail("scope", f"{rel} was deleted or is not a regular file"), sources
            if rel.endswith(".py"):
                try:
                    ast.parse(target.read_bytes(), filename=rel)
                except (SyntaxError, ValueError) as exc:
                    return fail("syntax", f"Syntax error in {rel}: {exc}"), sources
        return None, sources

    @staticmethod
    def _focused_failure(
        report: VerificationReport,
        step: Step,
        mandatory: frozenset[str],
        *,
        limit: int = 6000,
        case_limit: int = 1500,
    ) -> str:
        problems: list[str] = []
        if report.collect_errors:
            problems.append(f"{len(report.collect_errors)} collection error(s)")
        for module in step.new_tests:
            if not module_cases(report, module.path):
                problems.append(f"{module.path} contributed no runnable case")
        not_passed = sorted(mandatory - report.passed_ids)
        if not_passed:
            problems.append(
                f"{len(not_passed)} mandatory case(s) did not pass: {', '.join(not_passed[:10])}"
            )
        if report.exitstatus != 0 and not problems:
            problems.append(f"pytest exited with status {report.exitstatus}")
        if not problems:
            return ""
        return (
            "; ".join(problems)
            + "\n\n"
            + report_failures(report, mandatory, limit=limit, case_limit=case_limit)
        )

    @staticmethod
    def _regression_failure(
        report: VerificationReport,
        mandatory: frozenset[str],
        baseline_passed: frozenset[str],
        accepted_mandatory: frozenset[str],
        *,
        limit: int = 6000,
        case_limit: int = 1500,
    ) -> str:
        required = mandatory | baseline_passed | accepted_mandatory
        broken = sorted(required - report.passed_ids)
        problems: list[str] = []
        if report.collect_errors:
            problems.append(f"{len(report.collect_errors)} collection error(s) in the full suite")
        if broken:
            problems.append(
                f"{len(broken)} previously passing or mandatory case(s) regressed: {', '.join(broken[:10])}"
            )
        if report.exitstatus != 0:
            problems.append(f"full suite exited with status {report.exitstatus}")
        if not problems:
            return ""
        return (
            "; ".join(problems)
            + "\n\n"
            + report_failures(report, frozenset(broken), limit=limit, case_limit=case_limit)
        )

    async def _run_check_commands(
        self,
        snapshot: Path,
        worktree: Path,
        *,
        step: Step | None,
        last_checkpoint_commit: str | None,
    ) -> tuple[str | None, GateResult | None]:
        commands = self.config.docker.check_commands
        if not isinstance(self.runner, CheckRunner):
            raise InfrastructureError("Configured runner does not support docker.check_commands")
        failures: list[str] = []
        for cmd in commands:
            res = await self.runner.run_check(snapshot, cmd)
            if res.timed_out:
                cmd_str = shlex.join(cmd)
                reason = f"check `{cmd_str}` timed out"
                if step is None or last_checkpoint_commit is None:
                    return None, GateResult(
                        outcome="infra_error",
                        stage="timeout",
                        summary=f"baseline {reason}",
                        pause_reason=PauseReason.INFRA_UNAVAILABLE,
                    )
                emit_event(EventKind.VERIFY_STAGE, stage="control", status="started", reason=reason)

                async def _probe(
                    directory: Path, argv: Sequence[str] = cmd
                ) -> tuple[bool, int, str]:
                    assert isinstance(self.runner, CheckRunner)
                    r = await self.runner.run_check(directory, argv)
                    return r.timed_out, r.returncode, r.output

                return None, await self._control_exec(
                    worktree,
                    step,
                    snapshot,
                    last_checkpoint_commit,
                    "checks",
                    reason,
                    _probe,
                )
            if res.returncode != 0:
                cmd_str = shlex.join(cmd)
                body = (
                    _clip(res.output, self._limits.failure_case_chars)
                    if res.output
                    else "no output"
                )
                failures.append(f"Check `{cmd_str}` failed (exit {res.returncode}):\n{body}")
        if not failures:
            return None, None
        eof_issues: list[str] = []
        if step is not None:
            for write in step.writes:
                if not write.path.endswith(".py"):
                    continue
                target = resolve_inside(snapshot, write.path)
                if not target.is_file():
                    continue
                raw = target.read_bytes()
                if raw and not raw.endswith(b"\n"):
                    eof_issues.append(f"{write.path} (missing trailing newline)")
                elif raw.endswith(b"\n\n"):
                    eof_issues.append(f"{write.path} (extra trailing blank line(s))")
        if eof_issues:
            failures.append("Trailing newline issues in changed files: " + ", ".join(eof_issues))
        return _clip("\n\n".join(failures), self._limits.failure_report_chars), None

    async def _control(
        self,
        worktree: Path,
        step: Step,
        nodeids: Sequence[str],
        candidate: Path,
        checkpoint: str,
        stage: Stage,
        first: RunnerResult,
    ) -> GateResult:
        """Timeout or crash: compare with the checkpoint, then repeat the candidate once."""
        reason = "timed out" if first.timed_out else f"crashed (exit {first.returncode})"

        async def _probe(directory: Path) -> tuple[bool, int, str]:
            r = await self.runner.run(directory, nodeids)
            return r.crashed, r.returncode, r.output_tail

        return await self._control_exec(
            worktree, step, candidate, checkpoint, stage, reason, _probe
        )

    async def _control_exec(
        self,
        worktree: Path,
        step: Step,
        candidate: Path,
        checkpoint: str,
        stage: Stage,
        reason: str,
        probe: Callable[[Path], Awaitable[tuple[bool, int, str]]],
    ) -> GateResult:
        tests = {m.path: m.content.encode() for m in step.new_tests}
        control_dir = await snapshot_commit(worktree, checkpoint, tests)
        try:
            c_crashed, _, c_tail = await probe(control_dir)
        finally:
            shutil.rmtree(control_dir, ignore_errors=True)
        evidence = f"{stage} run {reason}"
        if c_crashed:
            return GateResult(
                outcome="infra_error",
                stage="timeout",
                summary=f"{evidence}; the checkpoint control also failed to complete.\n{c_tail[-2000:]}",
                pause_reason=PauseReason.INFRA_UNAVAILABLE,
            )
        r_crashed, _, r_tail = await probe(candidate)
        if r_crashed:
            return GateResult(
                outcome="failed",
                stage="timeout",
                summary=f"{evidence} reproducibly while the checkpoint completes.\n{r_tail[-3000:]}",
            )
        return GateResult(
            outcome="flaky",
            stage="timeout",
            summary=f"{evidence}, but an identical rerun completed. Treating as flaky.",
            pause_reason=PauseReason.FLAKY_TEST_DETECTED,
        )


def pre_edit_problems(
    report: VerificationReport, step: Step, source_modules: Sequence[str]
) -> list[str]:
    """Problems that belong to the planner before any inference.

    A collection error in a new test module is acceptable only when it reports a missing
    name from the project's own packages (the public interface the step will add).
    """
    problems: list[str] = []
    new_modules = {m.path for m in step.new_tests}
    for error in report.collect_errors:
        module = error.nodeid.split("::", 1)[0]
        text = error.longrepr
        expected = (
            module in new_modules
            and any(
                marker in text
                for marker in (
                    "ImportError: cannot import name",
                    "AttributeError",
                    "ModuleNotFoundError: No module named",
                )
            )
            and any(f"'{name}" in text or f"{name}." in text for name in source_modules)
        )
        if not expected:
            problems.append(
                f"{error.nodeid or '<session>'}: {text.strip().splitlines()[-1] if text.strip() else 'collection error'}"
            )
    collected = set(report.collected)
    problems.extend(
        f"{node}: not collected" for node in step.existing_tests if node not in collected
    )
    return problems
