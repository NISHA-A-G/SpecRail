"""Run state machine: submission, step execution, attempts, commits, revision and recovery.

The coordinator depends only on the shared protocols. It never trusts an agent summary:
a commit is created only from a persisted passing gate result for the same candidate.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

import anyio
import structlog
from anyio.abc import TaskGroup
from pydantic import ValidationError

from specrail.config import ProjectConfig
from specrail.events import (
    EventKind,
    EventSink,
    JsonlEventSink,
    bind_event_sink,
    bind_step_id,
    redact,
    summarize_report,
)
from specrail.protocols import StepRunnerProtocol, VerifierProtocol, WorkspaceProtocol
from specrail.schemas import (
    GateResult,
    InspectRunRequest,
    InspectRunResult,
    PauseReason,
    Plan,
    ResumePlanRequest,
    RunState,
    RunStatusResult,
    StartPlanRequest,
    StartPlanResult,
    Step,
    StepExecutionOutcome,
    StopPlanRequest,
    UpdatePlanRequest,
    UpdatePlanResult,
    UsageEvent,
    VerificationReport,
    WriteOperation,
)
from specrail.storage import (
    AttemptRow,
    RepoLock,
    RunRow,
    Storage,
    StorageError,
    private_dir,
    write_bounded,
)

log = structlog.get_logger("specrail.coordinator")

TERMINAL = frozenset({RunState.STOPPED, RunState.SUCCEEDED})
ACTIONS: dict[RunState, tuple[str, ...]] = {
    RunState.PREPARING: ("get_status", "inspect_run", "stop_plan"),
    RunState.RUNNING: ("get_status", "inspect_run", "stop_plan"),
    RunState.PAUSED: ("get_status", "inspect_run", "update_plan", "resume_plan", "stop_plan"),
    RunState.STOPPED: ("get_status", "inspect_run"),
    RunState.SUCCEEDED: ("get_status", "inspect_run"),
}
_MISSING_SYMBOL = re.compile(r"\b(ImportError|AttributeError|ModuleNotFoundError)\b")
_MISSING_MODULE = re.compile(r"No module named '([\w.]+)'")


class CoordinatorError(Exception):
    """A planner-recoverable rejection. The message is returned verbatim to Claude."""


class RepoInspector(Protocol):
    """Read-only repository facts needed for submission and step-entry checks."""

    async def commit_exists(self, repo: Path, sha: str) -> bool: ...
    async def file_exists(self, repo: Path, commit: str, path: str) -> bool: ...


class GitRepoInspector:
    async def _git(self, repo: Path, *args: str) -> tuple[int, str]:
        result = await anyio.run_process(
            ["git", "--no-optional-locks", "-C", str(repo), *args],
            check=False,
            env={"GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C", **_passthrough_env()},
        )
        return result.returncode, result.stdout.decode(errors="replace").strip()

    async def commit_exists(self, repo: Path, sha: str) -> bool:
        code, _ = await self._git(repo, "cat-file", "-e", f"{sha}^{{commit}}")
        return code == 0

    async def file_exists(self, repo: Path, commit: str, path: str) -> bool:
        code, kind = await self._git(repo, "cat-file", "-t", f"{commit}:{path}")
        return code == 0 and kind == "blob"


def _passthrough_env() -> dict[str, str]:
    keep = ("PATH", "HOME", "SYSTEMROOT", "USERPROFILE", "TMPDIR", "TEMP", "TMP")
    return {k: v for k, v in os.environ.items() if k in keep}


def plan_from_payload(payload: object) -> Plan:
    """Decoded MCP payloads go through JSON so strict tuple/enum fields accept arrays."""
    if isinstance(payload, Plan):
        return payload
    return Plan.model_validate_json(json.dumps(payload))


def format_validation_error(exc: ValidationError) -> str:
    lines = []
    for error in exc.errors(include_url=False, include_input=False):
        where = ".".join(str(part) for part in error["loc"]) or "plan"
        lines.append(f"{where}: {error['msg']}")
    return "Invalid plan:\n" + "\n".join(lines)


@dataclass
class _Worker:
    scope: anyio.CancelScope = field(default_factory=anyio.CancelScope)
    done: anyio.Event = field(default_factory=anyio.Event)
    stopping: bool = False
    step_started: float | None = None


class Coordinator:
    def __init__(
        self,
        config: ProjectConfig,
        storage: Storage,
        *,
        workspace: WorkspaceProtocol,
        verifier: VerifierProtocol,
        runner: StepRunnerProtocol,
        state_dir: Path,
        inspector: RepoInspector | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config = config
        self.storage = storage
        self.workspace = workspace
        self.verifier = verifier
        self.runner = runner
        self.inspector: RepoInspector = inspector or GitRepoInspector()
        self.state_dir = private_dir(state_dir)
        self.clock = clock
        self.lock = RepoLock(self.state_dir, config.repo_path)
        self._workers: dict[str, _Worker] = {}
        self._sinks: dict[str, JsonlEventSink] = {}
        self._tg: TaskGroup | None = None
        self._secrets = (config.inference.api_key.get_secret_value(),)

    # Lifecycle ----------------------------------------------------------

    def bind(self, task_group: TaskGroup) -> None:
        self._tg = task_group

    async def recover(self) -> None:
        """Reconcile runs left non-terminal by a previous process. Never resumes inference."""
        runs = self.storage.active_runs(self.config.repo_path)
        if not runs:
            return
        try:
            self.lock.acquire()
        except StorageError:
            log.warning("repo_owned_elsewhere", runs=[r.run_id for r in runs])
            return
        for run in runs:
            try:
                if run.pending_commit:
                    await self._reconcile(run)
                run = self.storage.require_run(run.run_id)
                if run.state in (RunState.PREPARING, RunState.RUNNING):
                    self._pause(
                        run.run_id,
                        PauseReason.INTERRUPTED,
                        "The SpecRail server restarted while this run was active. "
                        "Inspect it, then call resume_plan or stop_plan.",
                    )
            except Exception as exc:
                log.exception("recovery_failed", run_id=run.run_id)
                if self.storage.require_run(run.run_id).state != RunState.PAUSED:
                    self._pause(run.run_id, PauseReason.INFRA_UNAVAILABLE, f"Recovery: {exc}")

    async def shutdown(self) -> None:
        workers = list(self._workers.items())
        for _, worker in workers:
            worker.stopping = True
            worker.scope.cancel()
        with anyio.move_on_after(5, shield=True):
            for _, worker in workers:
                await worker.done.wait()
            if workers:
                await self.verifier.kill_active_container()
        for run_id, _ in workers:
            run = self.storage.require_run(run_id)
            if run.state in (RunState.PREPARING, RunState.RUNNING):
                self._pause(run_id, PauseReason.INTERRUPTED, "The SpecRail server shut down.")

    async def wait_for_worker(self, run_id: str) -> None:
        worker = self._workers.get(run_id)
        if worker is not None:
            await worker.done.wait()

    # MCP operations -----------------------------------------------------

    async def start_plan(self, request: StartPlanRequest) -> StartPlanResult:
        plan = request.plan
        digest = _digest(plan)
        existing = self.storage.get_run_by_request(request.request_id)
        if existing is not None:
            if existing.plan_digest != digest:
                raise CoordinatorError(
                    f"request_id {request.request_id!r} was already used for a different plan. "
                    "Use a fresh request_id for a new plan."
                )
            return self._start_result(existing)

        try:
            self.config.check_plan_paths(plan)
        except ValueError as exc:
            raise CoordinatorError(str(exc)) from exc
        repo = self.config.repo_path
        if not await self.inspector.commit_exists(repo, plan.base_commit):
            raise CoordinatorError(f"base_commit {plan.base_commit} does not exist in {repo}")
        dirty = await self.workspace.verify_clean_checkout(repo)
        if dirty:
            listed = ", ".join(sorted(dirty)[:20])
            raise CoordinatorError(
                "The developer checkout has uncommitted changes that would be absent from the "
                f"run: {listed}. Ask the developer to commit or set them aside, then plan from "
                "the resulting commit. SpecRail never stashes or resets developer changes."
            )
        await self._check_plan_against_repo(plan, 0, plan.base_commit)

        if self.storage.active_runs(repo):
            raise CoordinatorError(
                "A run is already active or paused for this repository. "
                "Resume or stop it before starting another."
            )
        self.lock.acquire()
        run_id = uuid.uuid4().hex
        try:
            run = self.storage.create_run(
                run_id=run_id,
                request_id=request.request_id,
                plan_digest=digest,
                repo_path=repo,
                branch_name=f"specrail/{run_id[:8]}-{plan.steps[0].id[:40]}",
                worktree_path=self.state_dir / "worktrees" / run_id,
                plan=plan,
            )
        except StorageError:
            self._release_if_idle()
            raise
        log.info("run_created", run_id=run_id, branch=run.branch_name, steps=len(plan.steps))
        self._event_sink(run_id).emit(
            EventKind.RUN_STARTED,
            branch=run.branch_name,
            goal=plan.goal,
            model_id=self.config.inference.model_id,
            base_commit=plan.base_commit,
            total_steps=len(plan.steps),
            steps=[s.id for s in plan.steps],
        )
        self._spawn(run_id)
        return self._start_result(run)

    def get_status(self, run_id: str) -> RunStatusResult:
        run = self.storage.require_run(run_id)
        plan = self.storage.get_plan(run_id)
        index = run.active_step_index
        step_id: str | None = None
        failed = 0
        elapsed = 0.0
        if index < len(plan.steps):
            step = plan.steps[index]
            row = self.storage.step_at(run_id, index)
            step_id = step.id
            failed = self.storage.failed_count(run_id, step.assignment_hash())
            elapsed = row.active_elapsed_s
            worker = self._workers.get(run_id)
            if worker is not None and worker.step_started is not None:
                elapsed += max(self.clock() - worker.step_started, 0.0)
        return RunStatusResult(
            run_id=run.run_id,
            state=run.state,
            branch_name=run.branch_name,
            revision=run.current_revision,
            active_step_id=step_id,
            active_step_index=index,
            total_steps=len(plan.steps),
            failed_attempts=failed,
            active_elapsed_s=round(elapsed, 3),
            current_commit=run.current_commit,
            pause_reason=run.pause_reason,
            pause_summary=self._clean(run.pause_summary) if run.pause_summary else None,
            available_actions=ACTIONS[run.state],
        )

    def pause_summary(self, run_id: str) -> str | None:
        return self.storage.require_run(run_id).pause_summary

    async def inspect_run(self, request: InspectRunRequest) -> InspectRunResult:
        run = self.storage.require_run(request.run_id)
        plan = self.storage.get_plan(run.run_id)
        index = min(run.active_step_index, len(plan.steps) - 1)
        step = plan.steps[index]
        row = self.storage.step_at(run.run_id, index)
        attempts = self.storage.attempts(run.run_id, step.assignment_hash())
        diff, changed = "", list(row.changed_paths)
        live = run.state != RunState.SUCCEEDED and run.worktree_ready
        if live and run.worktree_path.exists() and row.status != "completed":
            allowed = tuple(w.path for w in step.writes)
            _, changed = await self.workspace.compute_candidate_hash(run.worktree_path, allowed)
            diff = await self.workspace.get_diff(run.worktree_path, run.current_commit)
        elif attempts:
            diff = _read_text(attempts[-1].diff_file_path)
            changed = list(attempts[-1].changed_paths)
        lines = self._clean(diff).splitlines()
        total_pages = max(1, math.ceil(len(lines) / request.page_size))
        if request.page > total_pages:
            raise CoordinatorError(f"page {request.page} exceeds total_pages {total_pages}")
        start = (request.page - 1) * request.page_size
        return InspectRunResult(
            run_id=run.run_id,
            objective=step.objective,
            checkpoint=run.current_commit,
            changed_paths=tuple(sorted(changed)),
            diff="\n".join(lines[start : start + request.page_size]),
            page=request.page,
            total_pages=total_pages,
            pre_edit_evidence=self._clean_model(row.pre_edit) if row.pre_edit else None,
            attempts=tuple(self._clean_model(a.result) for a in attempts),
        )

    async def stop_plan(self, request: StopPlanRequest) -> RunStatusResult:
        run = self.storage.require_run(request.run_id)
        if run.state in TERMINAL:
            return self.get_status(run.run_id)
        self._require_owner()
        worker = self._workers.get(run.run_id)
        if worker is not None:
            worker.stopping = True
            worker.scope.cancel()
            with anyio.CancelScope(shield=True):
                await worker.done.wait()
                await self.verifier.kill_active_container()
        run = self.storage.require_run(run.run_id)
        if run.state not in TERMINAL:
            self.storage.set_state(run.run_id, RunState.STOPPED, stop_reason=request.reason)
            log.info("run_stopped", run_id=run.run_id, reason=request.reason)
            self._event_sink(run.run_id).emit(
                EventKind.RUN_STOPPED,
                reason=request.reason,
                commit=run.current_commit,
            )
            self._sinks.pop(run.run_id, None)
        self._release_if_idle()
        return self.get_status(run.run_id)

    async def update_plan(self, request: UpdatePlanRequest) -> UpdatePlanResult:
        run = self._paused_run(request.run_id, request.expected_revision)
        plan = self.storage.get_plan(run.run_id)
        index = run.active_step_index
        data = plan.model_dump(mode="json")
        data["steps"] = data["steps"][:index] + [
            s.model_dump(mode="json") for s in request.remaining_steps
        ]
        try:
            revised = Plan.model_validate_json(json.dumps(data))
            self.config.check_plan_paths(revised)
        except ValidationError as exc:
            raise CoordinatorError(format_validation_error(exc)) from exc
        except ValueError as exc:
            raise CoordinatorError(str(exc)) from exc
        await self._check_plan_against_repo(revised, index, run.current_commit)

        old_active, new_active = plan.steps[index], revised.steps[index]
        changed = old_active.assignment_hash() != new_active.assignment_hash()
        if changed and run.worktree_ready:
            diff = await self.workspace.get_diff(run.worktree_path, run.current_commit)
            write_bounded(
                self._run_dir(run.run_id) / "archive" / f"rev{run.current_revision}.diff", diff
            )
            await self.workspace.reset_to_commit(run.worktree_path, run.current_commit)
        try:
            revision = self.storage.revise_plan(
                run.run_id,
                expected_revision=request.expected_revision,
                plan=revised,
                reason=request.reason,
                reset_active=changed,
            )
        except StorageError as exc:
            raise CoordinatorError(str(exc)) from exc
        log.info("plan_revised", run_id=run.run_id, revision=revision, reset=changed)
        self._event_sink(run.run_id).emit(
            EventKind.PHASE_CHANGED,
            step_id=new_active.id,
            phase="plan_revised",
            revision=revision,
            active_assignment_changed=changed,
            reason=request.reason,
            remaining_steps=[s.id for s in revised.steps[index:]],
        )
        run = self.storage.require_run(run.run_id)
        return UpdatePlanResult(
            run_id=run.run_id,
            state=run.state,
            branch_name=run.branch_name,
            revision=revision,
            active_assignment_changed=changed,
        )

    async def resume_plan(self, request: ResumePlanRequest) -> RunStatusResult:
        run = self._paused_run(request.run_id, request.expected_revision)
        plan = self.storage.get_plan(run.run_id)
        index = run.active_step_index
        if index < len(plan.steps):
            step = plan.steps[index]
            row = self.storage.step_at(run.run_id, index)
            if self.storage.failed_count(run.run_id, step.assignment_hash()) >= self._max_failed:
                raise CoordinatorError(
                    f"Step {step.id!r} has used all {self._max_failed} attempts for its current "
                    "assignment. Review inspect_run evidence and revise the active step with "
                    "update_plan before resuming."
                )
            extension = row.budget_extension_s + request.extend_budget_s
            if self._remaining(row.active_elapsed_s, extension) <= 0:
                raise CoordinatorError(
                    f"Step {step.id!r} has no active time left. Pass extend_budget_s or narrow "
                    "the active step with update_plan."
                )
            if request.extend_budget_s:
                self.storage.update_step(run.run_id, index, budget_extension_s=extension)
        if run.pending_commit:
            await self._reconcile(run)
            run = self.storage.require_run(run.run_id)
            if run.pause_reason == PauseReason.RECONCILIATION_MISMATCH:
                raise CoordinatorError(run.pause_summary or "Reconciliation mismatch")
        self.storage.set_state(run.run_id, RunState.PREPARING)
        self._event_sink(run.run_id).emit(
            EventKind.PHASE_CHANGED,
            step_id=plan.steps[index].id if index < len(plan.steps) else None,
            phase="resuming",
            revision=run.current_revision,
            extend_budget_s=request.extend_budget_s,
        )
        self._spawn(run.run_id)
        return self.get_status(run.run_id)

    # Worker -------------------------------------------------------------

    def _spawn(self, run_id: str) -> None:
        if self._tg is None:
            raise CoordinatorError("The SpecRail worker is not running.")
        if run_id in self._workers:
            raise CoordinatorError(f"Run {run_id} already has an active worker.")
        worker = _Worker()
        self._workers[run_id] = worker
        self._tg.start_soon(self._drive, run_id, worker)

    async def _drive(self, run_id: str, worker: _Worker) -> None:
        bound = structlog.contextvars.bind_contextvars(run_id=run_id)
        sink = self._event_sink(run_id)
        try:
            with worker.scope, bind_event_sink(sink):
                try:
                    await self._execute(run_id, worker)
                except Exception as exc:
                    if worker.stopping:
                        return
                    log.exception("worker_failed")
                    if self.storage.require_run(run_id).state not in TERMINAL | {RunState.PAUSED}:
                        self._pause(
                            run_id,
                            PauseReason.INFRA_UNAVAILABLE,
                            f"{type(exc).__name__}: {exc}",
                        )
        finally:
            structlog.contextvars.reset_contextvars(**bound)
            self._workers.pop(run_id, None)
            worker.done.set()

    async def _execute(self, run_id: str, worker: _Worker) -> None:
        run = self.storage.require_run(run_id)
        if run.state == RunState.PREPARING:
            if not await self._prepare(run):
                return
            self.storage.set_state(run_id, RunState.RUNNING)
        plan = self.storage.get_plan(run_id)
        while True:
            run = self.storage.require_run(run_id)
            if run.state != RunState.RUNNING or worker.stopping:
                return
            if run.active_step_index >= len(plan.steps):
                await self._succeed(run)
                return
            if not await self._run_step(run, plan, worker):
                return

    async def _prepare(self, run: RunRow) -> bool:
        if run.pending_commit:
            await self._reconcile(run)
            run = self.storage.require_run(run.run_id)
            if run.state == RunState.PAUSED:
                return False
        if not run.worktree_ready:
            self._event_sink(run.run_id).emit(
                EventKind.PHASE_CHANGED,
                phase="creating_worktree",
                base_commit=run.base_commit,
                branch=run.branch_name,
            )
            await self.workspace.create_worktree(
                run.repo_path, run.base_commit, run.branch_name, run.worktree_path
            )
            self.storage.update_run(run.run_id, worktree_ready=1)
            self._event_sink(run.run_id).emit(EventKind.PHASE_CHANGED, phase="worktree_ready")
        if run.baseline is None:
            self._event_sink(run.run_id).emit(EventKind.PHASE_CHANGED, phase="baseline")
            started = self.clock()
            report = await self.verifier.run_baseline(run.worktree_path)
            self._event_sink(run.run_id).emit(
                EventKind.TEST_SUMMARY,
                **summarize_report("baseline", report, duration_s=self.clock() - started),
            )
            if report.exitstatus or report.collect_errors or not report.collected:
                self._pause(
                    run.run_id, PauseReason.BASELINE_FAILED, _report_summary("Baseline", report)
                )
                return False
            self.storage.update_run(run.run_id, baseline_tests_json=report.model_dump_json())
        return True

    async def _run_step(self, run: RunRow, plan: Plan, worker: _Worker) -> bool:
        """Execute the active step. Returns True when the cursor advanced."""
        index = run.active_step_index
        step = plan.steps[index]
        row = self.storage.step_at(run.run_id, index)
        wt = run.worktree_path
        structlog.contextvars.bind_contextvars(step_id=step.id)
        sink = self._event_sink(run.run_id)
        with bind_step_id(step.id):
            if row.status == "pending" or row.pre_edit is None or row.protected_hashes is None:
                problems = await self._entry_problems(run, step)
                if problems:
                    self._pause(run.run_id, PauseReason.STEP_ENTRY_ERROR, "\n".join(problems))
                    return False
                sink.emit(
                    EventKind.PHASE_CHANGED,
                    step_id=step.id,
                    phase="pre_edit",
                    step_index=index,
                    total_steps=len(plan.steps),
                    existing_tests=list(step.existing_tests),
                    new_tests=[t.path for t in step.new_tests],
                )
                await self.workspace.materialize_new_tests(wt, step)
                protected = await self.workspace.snapshot_protected_hashes(wt)
                started = self.clock()
                pre_edit = await self.verifier.run_pre_edit(wt, step)
                sink.emit(
                    EventKind.TEST_SUMMARY,
                    step_id=step.id,
                    **summarize_report(
                        "pre_edit",
                        pre_edit,
                        mandatory=frozenset(step.existing_tests),
                        duration_s=self.clock() - started,
                    ),
                )
                self.storage.update_step(
                    run.run_id,
                    index,
                    pre_edit_evidence_json=pre_edit.model_dump_json(),
                    protected_hashes_json=json.dumps(protected, sort_keys=True),
                )
                problem = _pre_edit_problem(step, pre_edit)
                if problem:
                    self._pause(run.run_id, PauseReason.PRE_EDIT_TEST_ERROR, problem)
                    return False
                self.storage.update_step(run.run_id, index, status="active")
                row = self.storage.step_at(run.run_id, index)
            assert row.pre_edit is not None and row.protected_hashes is not None

            control = StepControl(self, run, step, index, row.protected_hashes, event_sink=sink)
            allowed = tuple(w.path for w in step.writes)
            digest, _ = await self.workspace.compute_candidate_hash(wt, allowed)
            cached = self.storage.find_attempt(run.run_id, step.assignment_hash(), digest)
            if cached is not None and cached.result.outcome == "passed":
                return await self._commit(run, step, index, cached)

            remaining = self._remaining(row.active_elapsed_s, row.budget_extension_s)
            sink.emit(
                EventKind.PHASE_CHANGED,
                step_id=step.id,
                phase="implementing",
                step_index=index,
                total_steps=len(plan.steps),
                objective=step.objective,
                failed_attempts=row.failed_attempts,
                max_attempts=self._max_failed,
                remaining_s=round(remaining, 1),
            )
            outcome: StepExecutionOutcome | None = None
            worker.step_started = self.clock()
            try:
                with anyio.move_on_after(remaining) as budget:
                    outcome = await self.runner.run_step(
                        run_id=run.run_id,
                        goal=plan.goal,
                        context=plan.context,
                        control=control,
                        step=step,
                        worktree=wt,
                        accepted_summary=self._accepted_summary(run.run_id, plan),
                        pre_edit_report=row.pre_edit,
                        remaining_budget_s=remaining,
                    )
            finally:
                control.closed = True
                self.storage.add_elapsed(run.run_id, index, self.clock() - worker.step_started)
                worker.step_started = None

            if control.passing is not None:
                return await self._commit(run, step, index, control.passing)
            if control.pause is not None and control.pause.pause_reason is not None:
                self._pause(run.run_id, control.pause.pause_reason, control.pause.summary)
            elif budget.cancelled_caught:
                self._pause(
                    run.run_id,
                    PauseReason.TIME_BUDGET_EXCEEDED,
                    f"Step {step.id!r} used its active-time budget. The candidate is preserved; "
                    "extend the budget with resume_plan or narrow the step with update_plan.",
                )
            elif outcome is not None and outcome.pause_reason is not None:
                self._pause(run.run_id, outcome.pause_reason, _outcome_summary(outcome))
            else:
                summary = outcome.summary if outcome else "no outcome"
                self._pause(
                    run.run_id,
                    PauseReason.AGENT_BLOCKED,
                    f"The local agent stopped without a passing verification: {summary}",
                )
            return False

    async def _commit(self, run: RunRow, step: Step, index: int, attempt: AttemptRow) -> bool:
        """Commit a persisted passing candidate. Shielded so stop waits for the record."""
        wt = run.worktree_path
        allowed = tuple(w.path for w in step.writes)
        with anyio.CancelScope(shield=True):
            digest, paths = await self.workspace.compute_candidate_hash(wt, allowed)
            if digest != attempt.candidate_hash:
                self._pause(
                    run.run_id,
                    PauseReason.RECONCILIATION_MISMATCH,
                    "The candidate changed after it passed verification. Nothing was committed.",
                )
                return False
            stage = sorted(set(paths) | {t.path for t in step.new_tests})
            tree = await self.workspace.stage_and_write_tree(wt, stage)
            if (await self.workspace.compute_candidate_hash(wt, allowed))[0] != digest:
                self._pause(
                    run.run_id,
                    PauseReason.RECONCILIATION_MISMATCH,
                    "Staged content differs from the tested candidate. Nothing was committed.",
                )
                return False
            pending = {
                "parent_sha": run.current_commit,
                "expected_tree": tree,
                "step_id": step.id,
                "step_index": index,
                "candidate_hash": digest,
                "mandatory_ids": sorted(attempt.result.mandatory_ids),
                "changed_paths": sorted(paths),
            }
            self.storage.update_run(run.run_id, pending_commit_json=json.dumps(pending))
            sha = await self.workspace.commit_staged(wt, _commit_message(step))
            head, head_tree, parent = await self.workspace.inspect_head_tree_and_parent(wt)
            if head != sha or head_tree != tree or parent != run.current_commit:
                self._pause(
                    run.run_id,
                    PauseReason.RECONCILIATION_MISMATCH,
                    f"Commit {sha} does not match the expected tree {tree} on parent "
                    f"{run.current_commit}. Inspect the worktree before resuming.",
                )
                return False
            self.storage.complete_step(
                run.run_id,
                index,
                commit=sha,
                accepted_tests=attempt.result.mandatory_ids,
                changed_paths=sorted(paths),
            )
        log.info("step_committed", step_id=step.id, commit=sha)
        self._event_sink(run.run_id).emit(
            EventKind.STEP_COMMITTED,
            step_id=step.id,
            step_index=index,
            commit=sha,
            changed_paths=sorted(paths),
            accepted_tests=len(attempt.result.mandatory_ids),
        )
        return True

    async def _reconcile(self, run: RunRow) -> None:
        pending = run.pending_commit
        assert pending is not None
        head, tree, parent = await self.workspace.inspect_head_tree_and_parent(run.worktree_path)
        if tree == pending["expected_tree"] and parent == pending["parent_sha"]:
            self.storage.complete_step(
                run.run_id,
                int(pending["step_index"]),
                commit=head,
                accepted_tests=frozenset(pending["mandatory_ids"]),
                changed_paths=list(pending["changed_paths"]),
            )
            log.info("commit_reconciled", commit=head)
        elif head == pending["parent_sha"]:
            self.storage.update_run(run.run_id, pending_commit_json=None)
            log.info("commit_not_recorded", parent=head)
        else:
            if run.state != RunState.PAUSED:
                self._pause(
                    run.run_id,
                    PauseReason.RECONCILIATION_MISMATCH,
                    f"Worktree HEAD {head} matches neither the pending commit on "
                    f"{pending['parent_sha']} nor its parent. Unexplained changes were kept.",
                )
            else:
                # Re-pause through PREPARING so the recorded reason reflects the mismatch.
                self.storage.set_state(run.run_id, RunState.PREPARING)
                self._pause(
                    run.run_id,
                    PauseReason.RECONCILIATION_MISMATCH,
                    f"Worktree HEAD {head} does not match the pending commit record.",
                )

    async def _succeed(self, run: RunRow) -> None:
        self.storage.set_state(run.run_id, RunState.SUCCEEDED)
        log.info("run_succeeded", branch=run.branch_name, commit=run.current_commit)
        self._event_sink(run.run_id).emit(
            EventKind.RUN_SUCCEEDED,
            branch=run.branch_name,
            commit=run.current_commit,
        )
        self._sinks.pop(run.run_id, None)
        try:
            await self.workspace.remove_worktree(run.repo_path, run.worktree_path)
        except Exception:
            log.exception("worktree_cleanup_failed")
        self._release_if_idle()

    # Checks -------------------------------------------------------------

    async def _check_plan_against_repo(self, plan: Plan, start: int, commit: str) -> None:
        repo = self.config.repo_path
        created: set[str] = set()
        problems: list[str] = []
        for step in plan.steps[start:]:
            for write in step.writes:
                if write.path in created:
                    continue
                exists = await self.inspector.file_exists(repo, commit, write.path)
                if write.operation == WriteOperation.CREATE:
                    created.add(write.path)
                    if exists:
                        problems.append(f"{step.id}: create target {write.path} already exists")
                elif not exists:
                    problems.append(
                        f"{step.id}: edit target {write.path} does not exist at {commit[:12]} "
                        "and no earlier step creates it"
                    )
            for test in step.new_tests:
                if await self.inspector.file_exists(repo, commit, test.path):
                    problems.append(
                        f"{step.id}: new test {test.path} would overwrite a tracked file; "
                        "use a fresh module name"
                    )
        if problems:
            raise CoordinatorError("Plan does not match the repository:\n" + "\n".join(problems))

    async def _entry_problems(self, run: RunRow, step: Step) -> list[str]:
        problems = []
        for write in step.writes:
            exists = await self.inspector.file_exists(run.repo_path, run.current_commit, write.path)
            if write.operation == WriteOperation.EDIT and not exists:
                problems.append(f"Edit target {write.path} is missing at the checkpoint")
            if write.operation == WriteOperation.CREATE and exists:
                problems.append(f"Create target {write.path} already exists at the checkpoint")
        return problems

    # Helpers ------------------------------------------------------------

    @property
    def _max_failed(self) -> int:
        return self.config.budgets.max_failed_attempts

    def _remaining(self, elapsed: float, extension: float) -> float:
        return self.config.budgets.step_active_budget_s + extension - elapsed

    def _pause(self, run_id: str, reason: PauseReason, summary: str) -> None:
        cleaned = self._clean(summary)
        self.storage.set_state(run_id, RunState.PAUSED, pause_reason=reason, pause_summary=cleaned)
        log.info("run_paused", run_id=run_id, reason=reason.value)
        self._event_sink(run_id).emit(
            EventKind.RUN_PAUSED,
            reason=reason.value,
            summary=cleaned,
        )

    def _paused_run(self, run_id: str, expected_revision: int) -> RunRow:
        run = self.storage.require_run(run_id)
        if run.state != RunState.PAUSED:
            raise CoordinatorError(f"Run {run_id} is {run.state}; this requires a paused run.")
        if run.current_revision != expected_revision:
            raise CoordinatorError(
                f"Stale revision {expected_revision}; the current revision is "
                f"{run.current_revision}. Call get_status and retry."
            )
        self._require_owner()
        return run

    def _require_owner(self) -> None:
        try:
            self.lock.acquire()
        except StorageError as exc:
            raise CoordinatorError(str(exc)) from exc

    def _release_if_idle(self) -> None:
        if not self.storage.active_runs(self.config.repo_path):
            self.lock.release()

    def _run_dir(self, run_id: str) -> Path:
        return private_dir(self.state_dir / "runs" / run_id)

    def _event_sink(self, run_id: str) -> JsonlEventSink:
        sink = self._sinks.get(run_id)
        if sink is None:
            sink = JsonlEventSink(
                self._run_dir(run_id) / "events.jsonl",
                run_id=run_id,
                secrets=self._secrets,
            )
            self._sinks[run_id] = sink
        return sink

    def _start_result(self, run: RunRow) -> StartPlanResult:
        return StartPlanResult(
            run_id=run.run_id,
            state=run.state,
            branch_name=run.branch_name,
            revision=run.current_revision,
        )

    def _accepted_summary(self, run_id: str, plan: Plan) -> str:
        lines = []
        for row in self.storage.steps(run_id):
            if row.status == "completed" and row.step_index < len(plan.steps):
                step = plan.steps[row.step_index]
                lines.append(
                    f"- {step.id} at {str(row.accepted_commit)[:12]}: {step.objective} "
                    f"(changed: {', '.join(row.changed_paths) or 'tests only'})"
                )
        return "\n".join(lines) or "No earlier steps."

    def _clean(self, text: str) -> str:
        return redact(text, self._secrets)

    def _clean_model[M: (GateResult, VerificationReport)](self, model: M) -> M:
        # Redact decoded strings so a token cannot consume JSON delimiters.
        def clean(value: object) -> object:
            if isinstance(value, str):
                return self._clean(value)
            if isinstance(value, list):
                return [clean(item) for item in value]
            if isinstance(value, dict):
                return {self._clean(key): clean(item) for key, item in value.items()}
            return value

        return type(model).model_validate_json(json.dumps(clean(model.model_dump(mode="json"))))


class StepControl:
    """Bound to one active step. Hashes, deduplicates, gates and persists every candidate."""

    def __init__(
        self,
        coordinator: Coordinator,
        run: RunRow,
        step: Step,
        index: int,
        protected_hashes: dict[str, str],
        *,
        event_sink: EventSink | None = None,
    ) -> None:
        self._c = coordinator
        self._run = run
        self._step = step
        self._index = index
        self._protected = protected_hashes
        self._assignment = step.assignment_hash()
        self.event_sink: EventSink = event_sink or coordinator._event_sink(run.run_id)
        self.passing: AttemptRow | None = None
        self.pause: GateResult | None = None
        self.closed = False

    async def record_usage(self, event: UsageEvent) -> None:
        self._c.storage.add_usage(self._run.run_id, self._step.id, event)

    async def verify(self, summary: str) -> GateResult:
        if self.passing is not None:
            return self.passing.result
        if self.pause is not None:
            return self.pause
        if self.closed:
            return GateResult(
                outcome="failed", stage="scope", summary="This step is no longer active."
            )
        c, run, step = self._c, self._run, self._step
        allowed = tuple(w.path for w in step.writes)
        digest, paths = await c.workspace.compute_candidate_hash(run.worktree_path, allowed)
        if not paths:
            result = GateResult(
                outcome="no_change",
                stage="scope",
                summary=(
                    "No authorized source file differs from the checkpoint, so nothing was "
                    f"verified and no attempt was used. Objective: {step.objective}"
                ),
            )
            self.event_sink.emit(
                EventKind.VERIFY_FINISHED,
                step_id=step.id,
                outcome=result.outcome,
                stage=result.stage,
                cached=False,
                changed_paths=[],
                summary=result.summary,
            )
            return result
        cached = c.storage.find_attempt(run.run_id, self._assignment, digest)
        if cached is not None:
            if cached.result.outcome == "passed":
                self.passing = cached
            self.event_sink.emit(
                EventKind.VERIFY_FINISHED,
                step_id=step.id,
                outcome=cached.result.outcome,
                stage=cached.result.stage,
                cached=True,
                changed_paths=paths,
                summary=cached.result.summary,
            )
            return cached.result.model_copy(
                update={
                    "summary": "Unchanged candidate; returning the earlier result without "
                    "using another attempt. " + cached.result.summary
                }
            )

        result = await c.verifier.run_gate(
            run.worktree_path,
            step,
            self._protected,
            run.baseline.passed_ids if run.baseline else frozenset(),
            self._accepted_mandatory(),
            run.current_commit,
        )
        result = self._check_evidence(result)
        if result.outcome == "no_change":
            return result
        failed = c.storage.failed_count(run.run_id, self._assignment)
        if result.outcome == "failed":
            failed += 1
            if failed >= c.config.budgets.max_failed_attempts:
                result = result.model_copy(
                    update={
                        "pause_reason": PauseReason.MAX_ATTEMPTS_REACHED,
                        "summary": f"Failed candidate {failed} of "
                        f"{c.config.budgets.max_failed_attempts}; the run is paused for the "
                        "planner. " + result.summary,
                    }
                )
        with anyio.CancelScope(shield=True):
            diff = await c.workspace.get_diff(run.worktree_path, run.current_commit)
        attempt_dir = c._run_dir(run.run_id) / "attempts"
        stamp = f"{self._index:02d}-{digest[:16]}"
        diff_path = write_bounded(attempt_dir / f"{stamp}.diff", diff)
        log_path = write_bounded(attempt_dir / f"{stamp}.json", result.model_dump_json(indent=2))
        attempt = c.storage.add_attempt(
            run_id=run.run_id,
            step_id=step.id,
            revision=c.storage.require_run(run.run_id).current_revision,
            assignment_hash=self._assignment,
            candidate_hash=digest,
            changed_paths=paths,
            result=result,
            diff_file_path=diff_path,
            log_file_path=log_path,
            failed_count=failed,
        )
        log.info("candidate_verified", outcome=result.outcome, stage=result.stage, failed=failed)
        self.event_sink.emit(
            EventKind.VERIFY_FINISHED,
            step_id=step.id,
            outcome=result.outcome,
            stage=result.stage,
            cached=False,
            failed_attempts=failed,
            max_attempts=c.config.budgets.max_failed_attempts,
            changed_paths=paths,
            summary=result.summary,
        )
        if result.outcome == "passed":
            self.passing = attempt
        if result.pause_reason is not None:
            self.pause = result
        return result

    def _accepted_mandatory(self) -> frozenset[str]:
        accepted: set[str] = set()
        for row in self._c.storage.steps(self._run.run_id):
            if row.status == "completed":
                accepted |= row.accepted_tests
        return frozenset(accepted)

    def _check_evidence(self, result: GateResult) -> GateResult:
        if result.outcome != "passed":
            return result
        missing = [t for t in self._step.existing_tests if t not in result.mandatory_ids]
        missing += [
            t.path
            for t in self._step.new_tests
            if not any(m.startswith(f"{t.path}::") for m in result.mandatory_ids)
        ]
        if not missing:
            return result
        return GateResult(
            outcome="infra_error",
            stage="complete",
            summary=f"The verifier reported a pass without mandatory evidence for {missing}.",
            focused=result.focused,
            regression=result.regression,
            pause_reason=PauseReason.INFRA_UNAVAILABLE,
        )


def _digest(plan: Plan) -> str:
    return hashlib.sha256(plan.model_dump_json().encode()).hexdigest()


def _pre_edit_problem(step: Step, report: VerificationReport) -> str | None:
    collected = set(report.collected)
    missing = [t for t in step.existing_tests if t not in collected]
    if missing:
        return "Selected existing tests were not collected at the checkpoint: " + ", ".join(missing)
    new_paths = {t.path for t in step.new_tests}
    creations = [w.path for w in step.writes if w.operation == WriteOperation.CREATE]
    unexpected = [
        error
        for error in report.collect_errors
        if not (
            error.nodeid.split("::")[0] in new_paths
            and _expected_missing_symbol(error.longrepr, creations)
        )
    ]
    if unexpected:
        return "Test collection failed before implementation:\n" + "\n".join(
            f"{e.nodeid}: {e.longrepr[-1500:]}" for e in unexpected
        )
    return None


def _expected_missing_symbol(longrepr: str, creations: list[str]) -> bool:
    if "SyntaxError" in longrepr or not _MISSING_SYMBOL.search(longrepr):
        return False
    module = _MISSING_MODULE.search(longrepr)
    if module is None:
        return True
    dotted = module.group(1).replace(".", "/")
    return any(
        path.removesuffix(".py").endswith(dotted)
        or path.removesuffix("/__init__.py").endswith(dotted)
        for path in creations
    )


def _report_summary(label: str, report: VerificationReport) -> str:
    failing = sorted(set(report.collected) - report.passed_ids)
    parts = [f"{label} pytest exit status {report.exitstatus}; collected {len(report.collected)}."]
    if not report.collected:
        parts.append("No tests were collected.")
    parts += [f"Collection error {e.nodeid}: {e.longrepr[-800:]}" for e in report.collect_errors]
    if failing:
        parts.append("Not passing: " + ", ".join(failing[:30]))
    return "\n".join(parts)


def _outcome_summary(outcome: StepExecutionOutcome) -> str:
    parts = [outcome.summary]
    if outcome.missing_paths:
        parts.append("Missing paths: " + ", ".join(outcome.missing_paths))
    if outcome.evidence:
        parts.append("Evidence: " + outcome.evidence)
    return "\n".join(parts)


def _commit_message(step: Step) -> str:
    objective = " ".join(step.objective.split())
    short = objective if len(objective) <= 60 else objective[:57] + "..."
    return f"specrail({step.id}): {short}"


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


__all__ = [
    "Coordinator",
    "CoordinatorError",
    "GitRepoInspector",
    "RepoInspector",
    "StepControl",
    "format_validation_error",
    "plan_from_payload",
    "redact",
]
