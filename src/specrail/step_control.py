"""Collect verification evidence and count distinct candidate attempts for one step."""

from __future__ import annotations

from typing import TYPE_CHECKING

import anyio
import structlog

from specrail.events import (
    EventKind,
    EventSink,
)
from specrail.schemas import (
    GateResult,
    PauseReason,
    Step,
    UsageEvent,
)
from specrail.storage import (
    AttemptRow,
    RunRow,
    write_bounded,
)

log = structlog.get_logger("specrail.coordinator")


if TYPE_CHECKING:
    from specrail.coordinator import Coordinator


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
        max_attempts = c.config.budgets.max_failed_attempts
        if result.outcome == "failed":
            failed += 1
            if failed >= max_attempts:
                result = result.model_copy(
                    update={
                        "pause_reason": PauseReason.MAX_ATTEMPTS_REACHED,
                        "summary": f"Failed candidate {failed} of {max_attempts}; "
                        "the run is paused for the planner. " + result.summary,
                    }
                )
            else:
                result = result.model_copy(
                    update={
                        "summary": f"Failed candidate {failed} of {max_attempts} "
                        f"({max_attempts - failed} remaining). " + result.summary,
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
