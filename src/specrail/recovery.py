"""Reconcile interrupted runs with Git before allowing work to resume."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import structlog

from specrail.protocols import WorkspaceProtocol
from specrail.schemas import (
    PauseReason,
    RunState,
)
from specrail.storage import (
    RepoLock,
    RunRow,
    Storage,
    StorageError,
)

log = structlog.get_logger("specrail.coordinator")


@dataclass(frozen=True)
class RunRecovery:
    storage: Storage
    workspace: WorkspaceProtocol
    lock: RepoLock
    pause: Callable[[str, PauseReason, str], None]

    async def recover(self, repo_path: Path) -> None:
        """Reconcile runs left non-terminal by a previous process. Never resumes inference."""
        runs = self.storage.active_runs(repo_path)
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
                    await self.reconcile(run)
                run = self.storage.require_run(run.run_id)
                if run.state in (RunState.PREPARING, RunState.RUNNING):
                    self.pause(
                        run.run_id,
                        PauseReason.INTERRUPTED,
                        "The SpecRail server restarted while this run was active. "
                        "Inspect it, then call resume_plan or stop_plan.",
                    )
            except Exception as exc:
                log.exception("recovery_failed", run_id=run.run_id)
                if self.storage.require_run(run.run_id).state != RunState.PAUSED:
                    self.pause(run.run_id, PauseReason.INFRA_UNAVAILABLE, f"Recovery: {exc}")

    async def reconcile(self, run: RunRow) -> None:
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
                self.pause(
                    run.run_id,
                    PauseReason.RECONCILIATION_MISMATCH,
                    f"Worktree HEAD {head} matches neither the pending commit on "
                    f"{pending['parent_sha']} nor its parent. Unexplained changes were kept.",
                )
            else:
                # Re-pause through PREPARING so the recorded reason reflects the mismatch.
                self.storage.set_state(run.run_id, RunState.PREPARING)
                self.pause(
                    run.run_id,
                    PauseReason.RECONCILIATION_MISMATCH,
                    f"Worktree HEAD {head} does not match the pending commit record.",
                )
