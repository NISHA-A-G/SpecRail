"""Docker verification: disposable snapshots, a fixed pytest runner and the step gate.

The container never sees the live worktree, Git metadata, host secrets or the network.
The model cannot choose the command: node IDs come from the validated plan and module
paths from the step's materialized tests.
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
import io
import os
import shutil
import tarfile
import tempfile
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

from specrail._harness_reporter import SENTINEL
from specrail.config import DockerConfig, ProjectConfig
from specrail.events import EventKind, emit_event, summarize_report
from specrail.schemas import (
    CollectionError,
    GateResult,
    PauseReason,
    Step,
    VerificationReport,
)
from specrail.tools import is_excluded, report_failures
from specrail.workspace import Workspace, resolve_inside, sha256_file

_REPORTER = Path(__file__).with_name("_harness_reporter.py")
_TAIL = 6000
# Exit codes that mean the runner, not the candidate's assertions, went wrong.
_CRASH_CODES = frozenset({2, 3, 137, 139})
_DOCKER_FAILURE_CODES = frozenset({125, 126, 127})

Stage = Literal["scope", "syntax", "focused", "regression", "timeout", "complete"]


class InfrastructureError(RuntimeError):
    """Docker or the image is unavailable. Pause with INFRA_UNAVAILABLE; charge nothing."""


@dataclass(frozen=True, slots=True)
class RunnerResult:
    report: VerificationReport | None
    returncode: int
    timed_out: bool
    output_tail: str

    @property
    def crashed(self) -> bool:
        return self.timed_out or self.report is None or self.returncode in _CRASH_CODES

    def as_report(self) -> VerificationReport:
        """A report even when the runner died, so callers always see a failure."""
        if self.report is not None and not self.crashed:
            return self.report
        reason = "timed out" if self.timed_out else f"exited {self.returncode} without a report"
        return VerificationReport(
            exitstatus=self.returncode or 3,
            collected=self.report.collected if self.report else (),
            collect_errors=(
                CollectionError(nodeid="<runner>", longrepr=f"pytest {reason}\n{self.output_tail}"),
            ),
            outcomes=dict(self.report.outcomes) if self.report else {},
        )


def parse_report(stdout: str) -> VerificationReport | None:
    for line in reversed(stdout.splitlines()):
        if line.startswith(SENTINEL):
            try:
                return VerificationReport.model_validate_json(line[len(SENTINEL) :])
            except ValueError:
                return None
    return None


def _tail(text: str) -> str:
    lines = [line for line in text.splitlines() if not line.startswith(SENTINEL)]
    return "\n".join(lines)[-_TAIL:]


class PytestRunner(Protocol):
    async def run(self, snapshot: Path, nodeids: Sequence[str]) -> RunnerResult: ...
    async def kill(self) -> None: ...


def pytest_args(nodeids: Sequence[str]) -> list[str]:
    for node in nodeids:
        if not node or node.startswith(("-", "@")) or "\0" in node:
            raise ValueError(f"Refusing unsafe pytest selector: {node!r}")
    return [
        "-p",
        "_harness_reporter",
        "-p",
        "no:cacheprovider",
        "--continue-on-collection-errors",
        "--tb=short",
        "-q",
        *nodeids,
    ]


class DockerRunner:
    """Runs pytest in a fresh, locked-down, non-root container per invocation."""

    def __init__(self, docker: DockerConfig) -> None:
        self.cfg = docker
        self._active: set[str] = set()
        self._plugin_dir: Path | None = None

    def plugin_dir(self) -> Path:
        if self._plugin_dir is None or not self._plugin_dir.exists():
            directory = Path(tempfile.mkdtemp(prefix="specrail-plugin-"))
            shutil.copyfile(_REPORTER, directory / "_harness_reporter.py")
            _make_world_readable(directory)
            self._plugin_dir = directory
        return self._plugin_dir

    def command(self, snapshot: Path, name: str, argv: Sequence[str]) -> list[str]:
        cfg = self.cfg
        import_paths = ":".join(f"{cfg.workdir}/{p}" for p in cfg.python_import_paths)
        return [
            "docker",
            "run",
            "--rm",
            "--init",
            "--name",
            name,
            "--network=none",
            "--read-only",
            "--tmpfs",
            f"/tmp:rw,noexec,nosuid,size={cfg.tmpfs_size}",
            "-e",
            "TMPDIR=/tmp",
            "-e",
            "HOME=/tmp",
            "-e",
            "PYTHONDONTWRITEBYTECODE=1",
            "-e",
            f"PYTHONPATH=/harness_plugin:{import_paths}",
            f"--cpus={cfg.cpus}",
            f"--memory={cfg.memory}",
            f"--memory-swap={cfg.memory}",
            f"--pids-limit={cfg.pids_limit}",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges:true",
            "--user",
            cfg.container_user,
            "-w",
            cfg.workdir,
            "-v",
            f"{snapshot}:{cfg.workdir}:ro",
            "-v",
            f"{self.plugin_dir()}:/harness_plugin:ro",
            cfg.image,
            *argv,
        ]

    async def _execute(self, snapshot: Path, argv: Sequence[str]) -> tuple[int, str, str, bool]:
        name = f"specrail-verify-{uuid.uuid4().hex[:12]}"
        try:
            proc = await asyncio.create_subprocess_exec(
                *self.command(snapshot, name, argv),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except FileNotFoundError as exc:
            raise InfrastructureError("docker executable not found") from exc
        self._active.add(name)
        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(), timeout=self.cfg.test_timeout_s
            )
        except (TimeoutError, asyncio.CancelledError) as exc:
            await asyncio.shield(self._remove(name))
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
            await asyncio.shield(proc.wait())
            if isinstance(exc, asyncio.CancelledError):
                raise
            return 124, "", "", True
        finally:
            self._active.discard(name)
        out, err = stdout.decode(errors="replace"), stderr.decode(errors="replace")
        code = proc.returncode if proc.returncode is not None else -1
        if code in _DOCKER_FAILURE_CODES and SENTINEL not in out:
            raise InfrastructureError(f"docker run failed ({code}): {err.strip()[-1500:]}")
        return code, out, err, False

    async def run(self, snapshot: Path, nodeids: Sequence[str]) -> RunnerResult:
        code, out, err, timed_out = await self._execute(
            snapshot, ["python", "-m", "pytest", *pytest_args(nodeids)]
        )
        return RunnerResult(
            report=None if timed_out else parse_report(out),
            returncode=code,
            timed_out=timed_out,
            output_tail=_tail(out + ("\n" + err if err else "")),
        )

    async def check_import(self, snapshot: Path, module: str) -> str:
        """Return the file the image imports ``module`` from, with the snapshot mounted."""
        script = "import importlib,sys; print(importlib.import_module(sys.argv[1]).__file__)"
        code, out, err, timed_out = await self._execute(snapshot, ["python", "-c", script, module])
        if timed_out or code != 0:
            raise InfrastructureError(f"import check failed ({code}): {(err or out)[-1500:]}")
        return out.strip().splitlines()[-1] if out.strip() else ""

    async def _remove(self, name: str) -> None:
        proc = await asyncio.create_subprocess_exec(
            "docker",
            "rm",
            "-f",
            name,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await proc.wait()

    async def kill(self) -> None:
        for name in list(self._active):
            await asyncio.shield(self._remove(name))


def _make_world_readable(root: Path) -> None:
    """The container runs as an unprivileged user; snapshots are mounted read-only."""
    if os.name != "posix":
        return
    for directory, _, files in os.walk(root):
        os.chmod(directory, 0o755)
        for name in files:
            os.chmod(Path(directory) / name, 0o644)


async def snapshot_worktree(workspace: Workspace, worktree: Path) -> Path:
    """Copy visible project files (tracked plus authorized new files) to a fresh directory."""
    files = [rel for rel in await workspace.list_files(worktree) if not is_excluded(rel)]
    return await asyncio.to_thread(_copy_snapshot, worktree, files)


def _copy_snapshot(worktree: Path, files: list[str]) -> Path:
    dest = Path(tempfile.mkdtemp(prefix="specrail-snap-"))
    try:
        for rel in files:
            source = resolve_inside(worktree, rel)
            target = dest / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
        _make_world_readable(dest)
    except BaseException:
        shutil.rmtree(dest, ignore_errors=True)
        raise
    return dest


async def snapshot_commit(worktree: Path, commit: str, extra: dict[str, bytes]) -> Path:
    """Checkpoint contents from ``git archive`` plus the active step's test modules."""
    proc = await asyncio.create_subprocess_exec(
        "git",
        "-C",
        str(worktree),
        "archive",
        "--format=tar",
        commit,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    data, err = await proc.communicate()
    if proc.returncode != 0:
        raise InfrastructureError(f"git archive failed: {err.decode(errors='replace')[-500:]}")
    dest = Path(tempfile.mkdtemp(prefix="specrail-control-"))
    try:
        with tarfile.open(fileobj=io.BytesIO(data)) as archive:
            members = [
                m
                for m in archive.getmembers()
                if (m.isfile() or m.isdir()) and not is_excluded(m.name)
            ]
            archive.extractall(dest, members=members, filter="data")
        for rel, content in extra.items():
            target = resolve_inside(dest, rel)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        _make_world_readable(dest)
    except BaseException:
        shutil.rmtree(dest, ignore_errors=True)
        raise
    return dest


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
            failure = self._focused_failure(focused, step, mandatory)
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
        finally:
            shutil.rmtree(snapshot, ignore_errors=True)
        failure = self._regression_failure(
            regression, mandatory, baseline_passed, accepted_mandatory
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
    def _focused_failure(report: VerificationReport, step: Step, mandatory: frozenset[str]) -> str:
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
        return "; ".join(problems) + "\n\n" + report_failures(report, mandatory)

    @staticmethod
    def _regression_failure(
        report: VerificationReport,
        mandatory: frozenset[str],
        baseline_passed: frozenset[str],
        accepted_mandatory: frozenset[str],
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
        return "; ".join(problems) + "\n\n" + report_failures(report, frozenset(broken))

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
        tests = {m.path: m.content.encode() for m in step.new_tests}
        control_dir = await snapshot_commit(worktree, checkpoint, tests)
        try:
            control = await self.runner.run(control_dir, nodeids)
        finally:
            shutil.rmtree(control_dir, ignore_errors=True)
        evidence = f"{stage} run {'timed out' if first.timed_out else f'crashed (exit {first.returncode})'}"
        if control.crashed:
            return GateResult(
                outcome="infra_error",
                stage="timeout",
                summary=f"{evidence}; the checkpoint control also failed to complete.\n{control.output_tail[-2000:]}",
                pause_reason=PauseReason.INFRA_UNAVAILABLE,
            )
        repeat = await self.runner.run(candidate, nodeids)
        if repeat.crashed:
            return GateResult(
                outcome="failed",
                stage="timeout",
                summary=f"{evidence} reproducibly while the checkpoint completes.\n{repeat.output_tail[-3000:]}",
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
