from __future__ import annotations

from pathlib import Path
from typing import Protocol

from specrail.schemas import (
    Fact,
    GateResult,
    Step,
    StepExecutionOutcome,
    UsageEvent,
    VerificationReport,
)


class WorkspaceProtocol(Protocol):
    async def verify_clean_checkout(self, repo_path: Path) -> list[str]: ...
    async def create_worktree(
        self, repo_path: Path, base_commit: str, branch: str, dest: Path
    ) -> Path: ...
    async def materialize_new_tests(self, worktree: Path, step: Step) -> dict[str, str]: ...
    async def snapshot_protected_hashes(self, worktree: Path) -> dict[str, str]: ...
    async def compute_candidate_hash(
        self, worktree: Path, allowed_paths: tuple[str, ...]
    ) -> tuple[str, list[str]]: ...
    async def get_diff(self, worktree: Path, base_commit: str, path: str | None = None) -> str: ...
    async def reset_to_commit(self, worktree: Path, commit_sha: str) -> None: ...
    async def stage_and_write_tree(self, worktree: Path, paths: list[str]) -> str: ...
    async def commit_staged(self, worktree: Path, message: str) -> str: ...
    async def inspect_head_tree_and_parent(self, worktree: Path) -> tuple[str, str, str]: ...
    async def remove_worktree(self, repo_path: Path, worktree: Path) -> None: ...


class VerifierProtocol(Protocol):
    async def run_baseline(self, worktree: Path) -> VerificationReport: ...
    async def run_pre_edit(self, worktree: Path, step: Step) -> VerificationReport: ...
    async def run_gate(
        self,
        worktree: Path,
        step: Step,
        protected_hashes: dict[str, str],
        baseline_passed: frozenset[str],
        accepted_mandatory: frozenset[str],
        last_checkpoint_commit: str,
    ) -> GateResult: ...
    async def kill_active_container(self) -> None: ...


class StepRunnerProtocol(Protocol):
    async def run_step(
        self,
        run_id: str,
        goal: str,
        context: tuple[Fact, ...],
        control: StepControlProtocol,
        step: Step,
        worktree: Path,
        accepted_summary: str,
        pre_edit_report: VerificationReport,
        remaining_budget_s: float,
        *,
        prior_attempts: tuple[GateResult, ...] = (),
        failed_attempts: int = 0,
        conversation_path: Path | None = None,
    ) -> StepExecutionOutcome: ...


class StepControlProtocol(Protocol):
    """Injected by the coordinator for one active step only."""

    async def verify(self, summary: str) -> GateResult:
        """Hash, deduplicate, run the gate and persist before returning to the agent."""
        ...

    async def record_usage(self, event: UsageEvent) -> None: ...
