"""Coordinator, storage and MCP tests on in-memory protocol fakes. No Docker, Git or model."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import anyio
import pytest
from mcp import Client

from specrail.config import Budgets, ProjectConfig
from specrail.coordinator import Coordinator, CoordinatorError, GitRepoInspector, StepControl
from specrail.mcp_server import build_server
from specrail.protocols import StepControlProtocol
from specrail.schemas import (
    CaseResult,
    CollectionError,
    Fact,
    GateResult,
    InspectRunRequest,
    PauseReason,
    PhaseResult,
    Plan,
    ResumePlanRequest,
    RunState,
    StartPlanRequest,
    Step,
    StepExecutionOutcome,
    StopPlanRequest,
    UpdatePlanRequest,
    UsageEvent,
    VerificationReport,
)
from specrail.storage import (
    InvalidTransitionError,
    RepoLock,
    RepoLockedError,
    Storage,
    StorageError,
)

BASE_FILES = {
    "src/orders_api/schemas.py": "ORIGINAL schemas\n",
    "src/orders_api/service.py": "ORIGINAL service\n",
    "src/orders_api/repository.py": "ORIGINAL repository\n",
    "src/orders_api/time_utils.py": "ORIGINAL utils\n",
    "tests/test_orders.py": "def test_pagination(): pass\n",
    "tests/test_export.py": "def test_header(): pass\n",
}
BASELINE_IDS = ("tests/test_orders.py::test_pagination", "tests/test_export.py::test_header")


def _sha(text: str) -> str:
    return hashlib.sha1(text.encode()).hexdigest()


def report(ids: list[str] | tuple[str, ...], failing: tuple[str, ...] = ()) -> VerificationReport:
    ok = PhaseResult(outcome="passed", duration=0.0)
    bad = PhaseResult(outcome="failed", duration=0.0, longrepr="assert 1 == 2")
    return VerificationReport(
        exitstatus=1 if failing else 0,
        collected=tuple(ids),
        collect_errors=(),
        outcomes={
            i: CaseResult(phases={"setup": ok, "call": bad if i in failing else ok, "teardown": ok})
            for i in ids
        },
    )


class FakeWorld:
    """WorkspaceProtocol and RepoInspector backed by an in-memory commit graph."""

    def __init__(self, base: str) -> None:
        self.base = base
        self.commits: dict[str, dict[str, str]] = {base: dict(BASE_FILES)}
        self.parents: dict[str, str] = {base: "0" * 40}
        self.messages: dict[str, str] = {}
        self.head = base
        self.files: dict[str, str] = {}
        self.staged: dict[str, str] | None = None
        self.dirty: list[str] = []
        self.removed = False
        self.crash_after_commit = False
        self.resets: list[str] = []

    def tree(self, files: dict[str, str]) -> str:
        return _sha(json.dumps(sorted(files.items())))

    def changed(self, allowed: tuple[str, ...]) -> list[str]:
        head = self.commits[self.head]
        return sorted(p for p in allowed if self.files.get(p) != head.get(p))

    # WorkspaceProtocol
    async def verify_clean_checkout(self, repo_path: Path) -> list[str]:
        return list(self.dirty)

    async def create_worktree(
        self, repo_path: Path, base_commit: str, branch: str, dest: Path
    ) -> Path:
        self.files = dict(self.commits[base_commit])
        self.head = base_commit
        await anyio.Path(dest).mkdir(parents=True, exist_ok=True)
        return dest

    async def materialize_new_tests(self, worktree: Path, step: Step) -> dict[str, str]:
        for test in step.new_tests:
            self.files[test.path] = test.content
        return {t.path: _sha(t.content) for t in step.new_tests}

    async def snapshot_protected_hashes(self, worktree: Path) -> dict[str, str]:
        return {p: _sha(c) for p, c in self.files.items() if p.startswith("tests/")}

    async def compute_candidate_hash(
        self, worktree: Path, allowed_paths: tuple[str, ...]
    ) -> tuple[str, list[str]]:
        paths = self.changed(allowed_paths)
        return _sha(json.dumps([(p, _sha(self.files[p])) for p in paths])), paths

    async def get_diff(self, worktree: Path, base_commit: str, path: str | None = None) -> str:
        head = self.commits[base_commit]
        return "".join(
            f"--- a/{p}\n+++ b/{p}\n-{head.get(p, '')}+{c}"
            for p, c in sorted(self.files.items())
            if head.get(p) != c and not p.startswith("tests/")
        )

    async def reset_to_commit(self, worktree: Path, commit_sha: str) -> None:
        self.resets.append(commit_sha)
        self.files = dict(self.commits[commit_sha])
        self.head = commit_sha

    async def stage_and_write_tree(self, worktree: Path, paths: list[str]) -> str:
        self.staged = {**self.commits[self.head], **{p: self.files[p] for p in paths}}
        return self.tree(self.staged)

    async def commit_staged(self, worktree: Path, message: str) -> str:
        assert self.staged is not None
        sha = _sha(message + self.tree(self.staged) + self.head)
        self.commits[sha] = self.staged
        self.parents[sha] = self.head
        self.messages[sha] = message
        self.head, self.staged = sha, None
        if self.crash_after_commit:
            self.crash_after_commit = False
            raise RuntimeError("simulated crash after git commit")
        return sha

    async def inspect_head_tree_and_parent(self, worktree: Path) -> tuple[str, str, str]:
        return self.head, self.tree(self.commits[self.head]), self.parents[self.head]

    async def remove_worktree(self, repo_path: Path, worktree: Path) -> None:
        self.removed = True

    # RepoInspector
    async def commit_exists(self, repo: Path, sha: str) -> bool:
        return sha in self.commits

    async def file_exists(self, repo: Path, commit: str, path: str) -> bool:
        return path in self.commits.get(commit, {})

    @property
    def run_commits(self) -> list[str]:
        chain, sha = [], self.head
        while sha != self.base and sha in self.parents:
            chain.append(sha)
            sha = self.parents[sha]
        return chain[::-1]


class FakeVerifier:
    def __init__(self, world: FakeWorld) -> None:
        self.world = world
        self.baseline = report(BASELINE_IDS)
        self.checks_failure: str | None = None
        self.pre_edit_errors: tuple[CollectionError, ...] = ()
        self.gate_calls: list[dict[str, Any]] = []
        self.gate_override: Callable[[Step], GateResult] | None = None
        self.kills = 0

    async def run_baseline(self, worktree: Path) -> VerificationReport:
        return self.baseline

    async def run_checks(self, worktree: Path) -> str | None:
        return self.checks_failure

    async def run_pre_edit(self, worktree: Path, step: Step) -> VerificationReport:
        modules = {t.path for t in step.new_tests}
        errors = tuple(e for e in self.pre_edit_errors if e.nodeid.split("::")[0] in modules)
        return report(list(step.existing_tests)).model_copy(update={"collect_errors": errors})

    async def run_gate(
        self,
        worktree: Path,
        step: Step,
        protected_hashes: dict[str, str],
        baseline_passed: frozenset[str],
        accepted_mandatory: frozenset[str],
        last_checkpoint_commit: str,
    ) -> GateResult:
        self.gate_calls.append(
            {
                "step": step.id,
                "protected": protected_hashes,
                "baseline": baseline_passed,
                "accepted": accepted_mandatory,
                "checkpoint": last_checkpoint_commit,
            }
        )
        if self.gate_override is not None:
            return self.gate_override(step)
        ids = [*step.existing_tests, *(f"{t.path}::test_case" for t in step.new_tests)]
        changed = self.world.changed(tuple(w.path for w in step.writes))
        if all("GOOD" in self.world.files[p] for p in changed):
            return GateResult(
                outcome="passed",
                stage="complete",
                summary="all mandatory cases passed",
                focused=report(ids),
                mandatory_ids=frozenset(ids),
            )
        return GateResult(
            outcome="failed",
            stage="focused",
            summary=f"{ids[-1]} failed: assert 1 == 2",
            focused=report(ids, failing=(ids[-1],)),
        )

    async def kill_active_container(self) -> None:
        self.kills += 1


Action = Callable[[Step, StepControlProtocol], Awaitable[StepExecutionOutcome | None]]


class ScriptedRunner:
    """Writes each scripted candidate into every authorized file and verifies it."""

    def __init__(self, world: FakeWorld) -> None:
        self.world = world
        self.candidates: dict[str, list[str | None]] = {}
        self.calls: list[dict[str, Any]] = []
        self.results: list[GateResult] = []
        self.before_verify: Action | None = None
        self.custom: Action | None = None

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
    ) -> StepExecutionOutcome:
        self.calls.append(
            {
                "step": step,
                "goal": goal,
                "context": context,
                "accepted_summary": accepted_summary,
                "files": sorted(self.world.files),
                "budget": remaining_budget_s,
                "prior_attempts": prior_attempts,
                "failed_attempts": failed_attempts,
                "conversation_path": conversation_path,
            }
        )
        await control.record_usage(
            UsageEvent(
                model_id="fake",
                prompt_tokens=100,
                completion_tokens=20,
                tool_calls=3,
                duration_ms=5,
            )
        )
        if self.custom is not None:
            outcome = await self.custom(step, control)
            if outcome is not None:
                return outcome
        for content in self.candidates.get(step.id, ["GOOD"]):
            if content is not None:
                for write in step.writes:
                    self.world.files[write.path] = f"{content} {step.id}\n"
            if self.before_verify is not None:
                await self.before_verify(step, control)
            result = await control.verify("implemented")
            self.results.append(result)
            if result.outcome == "passed" or result.pause_reason is not None:
                break
        return StepExecutionOutcome(summary="finished")


@dataclass
class Harness:
    coord: Coordinator
    storage: Storage
    world: FakeWorld
    verifier: FakeVerifier
    runner: ScriptedRunner
    plan: Plan
    state_dir: Path
    config: ProjectConfig
    _ids: list[int] = field(default_factory=lambda: [0])

    def request(self, plan: Plan | None = None) -> StartPlanRequest:
        self._ids[0] += 1
        return StartPlanRequest(request_id=f"req-{self._ids[0]}", plan=plan or self.plan)

    async def start(self, plan: Plan | None = None) -> str:
        return (await self.coord.start_plan(self.request(plan))).run_id

    async def settle(self, run_id: str) -> RunState:
        with anyio.fail_after(10):
            await self.coord.wait_for_worker(run_id)
        return self.coord.get_status(run_id).state


@asynccontextmanager
async def harness(
    project_config: ProjectConfig,
    sample_plan: Plan,
    tmp_path: Path,
    *,
    world: FakeWorld | None = None,
    storage: Storage | None = None,
    config: ProjectConfig | None = None,
) -> AsyncIterator[Harness]:
    world = world or FakeWorld(sample_plan.base_commit)
    verifier, runner = FakeVerifier(world), ScriptedRunner(world)
    state_dir = tmp_path / "state"
    own_storage = storage is None
    storage = storage or Storage(state_dir / "specrail.sqlite3")
    config = config or project_config
    coord = Coordinator(
        config,
        storage,
        workspace=world,
        verifier=verifier,
        runner=runner,
        state_dir=state_dir,
        inspector=world,
    )
    try:
        async with anyio.create_task_group() as tg:
            coord.bind(tg)
            await coord.recover()
            yield Harness(coord, storage, world, verifier, runner, sample_plan, state_dir, config)
            await coord.shutdown()
            tg.cancel_scope.cancel()
    finally:
        coord.lock.release()
        if own_storage:
            storage.close()


def with_step(plan: Plan, index: int, **changes: Any) -> Plan:
    data = plan.model_dump(mode="json")
    data["steps"][index].update(changes)
    return Plan.model_validate_json(json.dumps(data))


# Storage ---------------------------------------------------------------


def test_storage_pragmas_tables_and_transactions(tmp_path: Path, sample_plan: Plan) -> None:
    storage = Storage(tmp_path / "db.sqlite3")
    conn = storage._conn
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"runs", "plan_revisions", "step_states", "attempts", "usage_events"} <= tables
    with pytest.raises(sqlite3.IntegrityError):
        event = UsageEvent(
            model_id="m", prompt_tokens=0, completion_tokens=0, tool_calls=0, duration_ms=0
        )
        storage.add_usage("missing", None, event)
    storage.create_run(
        run_id="r1",
        request_id="a",
        plan_digest="d",
        repo_path=tmp_path,
        branch_name="b",
        worktree_path=tmp_path / "w",
        plan=sample_plan,
    )
    with pytest.raises(sqlite3.OperationalError), storage.transaction() as tx:
        tx.execute("INSERT INTO usage_events (run_id, model_id, created_at) VALUES ('r1','m','t')")
        tx.execute("SELECT * FROM missing_table")
    assert conn.execute("SELECT COUNT(*) FROM usage_events").fetchone()[0] == 0
    storage.close()


def test_one_active_run_per_repo_and_transitions(tmp_path: Path, sample_plan: Plan) -> None:
    storage = Storage(tmp_path / "db.sqlite3")

    def create(run_id: str, request_id: str) -> None:
        storage.create_run(
            run_id=run_id,
            request_id=request_id,
            plan_digest="d",
            repo_path=tmp_path,
            branch_name=f"b-{run_id}",
            worktree_path=tmp_path / run_id,
            plan=sample_plan,
        )

    create("r1", "a")
    with pytest.raises(StorageError, match="already active"):
        create("r2", "b")
    with pytest.raises(StorageError, match="already in use"):
        create("r3", "a")
    with pytest.raises(InvalidTransitionError):
        storage.set_state("r1", RunState.SUCCEEDED)
    with pytest.raises(InvalidTransitionError, match="pause reason"):
        storage.set_state("r1", RunState.PAUSED)
    paused = storage.set_state("r1", RunState.PAUSED, pause_reason=PauseReason.INTERRUPTED)
    assert paused.pause_reason == PauseReason.INTERRUPTED
    with pytest.raises(StorageError, match="already active"):
        create("r2", "b")
    storage.set_state("r1", RunState.STOPPED, stop_reason="test")
    with pytest.raises(InvalidTransitionError):
        storage.set_state("r1", RunState.PREPARING)
    create("r2", "b")
    assert [s.step_id for s in storage.steps("r2")] == ["listing", "csv"]
    assert storage.get_plan("r2") == sample_plan
    storage.close()


def test_repo_lock_is_exclusive_across_holders(tmp_path: Path) -> None:
    first, second = RepoLock(tmp_path, tmp_path / "repo"), RepoLock(tmp_path, tmp_path / "repo")
    first.acquire()
    first.acquire()  # Re-entrant for the owner.
    with pytest.raises(RepoLockedError):
        second.acquire()
    first.release()
    second.acquire()
    assert second.held
    second.release()


async def test_git_repo_inspector_reads_commits_and_blobs(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "a.py").write_text("x = 1\n")
    env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid"}
    env |= {"GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
    for args in (["init", "-q"], ["add", "."], ["commit", "-q", "-m", "init"]):
        await anyio.run_process(["git", "-C", str(repo), *args], env={**os.environ, **env})
    head = (await anyio.run_process(["git", "-C", str(repo), "rev-parse", "HEAD"])).stdout
    sha = head.decode().strip()
    inspector = GitRepoInspector()
    assert await inspector.commit_exists(repo, sha)
    assert not await inspector.commit_exists(repo, "b" * 40)
    assert await inspector.file_exists(repo, sha, "src/a.py")
    assert not await inspector.file_exists(repo, sha, "src")  # Trees are not files.
    assert not await inspector.file_exists(repo, sha, "src/missing.py")


# Coordinator -------------------------------------------------------------


async def test_two_step_run_commits_each_verified_step(
    project_config: ProjectConfig, sample_plan: Plan, tmp_path: Path
) -> None:
    async with harness(project_config, sample_plan, tmp_path) as h:
        started = await h.coord.start_plan(h.request())
        assert started.state == RunState.PREPARING
        assert started.branch_name.startswith(f"specrail/{started.run_id[:8]}-listing")
        assert await h.settle(started.run_id) == RunState.SUCCEEDED

        status = h.coord.get_status(started.run_id)
        commits = h.world.run_commits
        assert len(commits) == 2 and status.current_commit == commits[-1]
        assert status.active_step_id is None and status.active_step_index == 2
        assert [h.world.messages[c].split(":")[0] for c in commits] == [
            "specrail(listing)",
            "specrail(csv)",
        ]
        first_tree = h.world.commits[commits[0]]
        assert first_tree["tests/test_date_range.py"] == sample_plan.steps[0].new_tests[0].content
        assert "tests/test_csv_dates.py" not in first_tree
        assert h.world.removed and not h.coord.lock.held
        assert h.verifier.gate_calls[1]["checkpoint"] == commits[0]
        assert "tests/test_date_range.py::test_case" in h.verifier.gate_calls[1]["accepted"]
        assert h.verifier.gate_calls[0]["baseline"] == frozenset(BASELINE_IDS)
        assert "listing at" in h.runner.calls[1]["accepted_summary"]
        assert h.storage.usage_totals(started.run_id)["prompt_tokens"] == 200


async def test_future_step_contents_never_reach_the_active_step(
    project_config: ProjectConfig, sample_plan: Plan, tmp_path: Path
) -> None:
    plan = with_step(sample_plan, 1, instructions="FUTURE-MARKER only for step two")
    async with harness(project_config, plan, tmp_path) as h:
        h.runner.candidates["listing"] = ["GOOD"]
        h.runner.custom = None
        run_id = await h.start()
        assert await h.settle(run_id) == RunState.SUCCEEDED
        first = h.runner.calls[0]
        assert first["step"].id == "listing"
        assert "FUTURE-MARKER" not in json.dumps(
            {k: str(v) for k, v in first.items() if k != "step"}
        )
        assert "FUTURE-MARKER" not in first["step"].model_dump_json()
        assert "tests/test_csv_dates.py" not in first["files"]


async def test_start_is_idempotent_and_reservation_blocks_competitors(
    project_config: ProjectConfig, sample_plan: Plan, tmp_path: Path
) -> None:
    async with harness(project_config, sample_plan, tmp_path) as h:

        async def block(step: Step, control: StepControlProtocol) -> StepExecutionOutcome:
            return StepExecutionOutcome(
                summary="need repository adapter",
                pause_reason=PauseReason.AGENT_BLOCKED,
                missing_paths=("src/orders_api/adapter.py",),
                evidence="service.py:12 calls adapter.export()",
            )

        h.runner.custom = block
        request = h.request()
        first = await h.coord.start_plan(request)
        assert await h.coord.start_plan(request) == first
        changed = request.model_copy(update={"plan": with_step(sample_plan, 0, objective="X")})
        with pytest.raises(CoordinatorError, match="different plan"):
            await h.coord.start_plan(changed)
        assert await h.settle(first.run_id) == RunState.PAUSED
        assert h.coord.get_status(first.run_id).pause_reason == PauseReason.AGENT_BLOCKED
        summary = h.coord.get_status(first.run_id).pause_summary or ""
        assert "src/orders_api/adapter.py" in summary and "adapter.export" in summary
        with pytest.raises(CoordinatorError, match="already active or paused"):
            await h.start()

        # A second process sharing the state directory cannot take the repository.
        other_db = Storage(tmp_path / "other" / "db.sqlite3")
        other = Coordinator(
            project_config,
            other_db,
            workspace=h.world,
            verifier=h.verifier,
            runner=h.runner,
            state_dir=h.state_dir,
            inspector=h.world,
        )
        async with anyio.create_task_group() as tg:
            other.bind(tg)
            with pytest.raises(RepoLockedError):
                await other.start_plan(h.request())
        other_db.close()
        assert len(h.runner.calls) == 1


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda h: setattr(h.world, "dirty", ["notes.txt"]), "uncommitted changes"),
        (lambda h: h.world.commits.pop(h.plan.base_commit), "does not exist"),
        (
            lambda h: h.world.commits[h.plan.base_commit].pop("src/orders_api/service.py"),
            "edit target src/orders_api/service.py",
        ),
        (
            lambda h: h.world.commits[h.plan.base_commit].update(
                {"tests/test_date_range.py": "x = 1\n"}
            ),
            "overwrite a tracked file",
        ),
        (
            lambda h: h.world.commits[h.plan.base_commit].pop("tests/test_orders.py"),
            r"existing test module tests/test_orders\.py",
        ),
    ],
)
async def test_rejected_submission_runs_no_inference(
    project_config: ProjectConfig,
    sample_plan: Plan,
    tmp_path: Path,
    mutate: Callable[[Harness], object],
    message: str,
) -> None:
    async with harness(project_config, sample_plan, tmp_path) as h:
        mutate(h)
        with pytest.raises(CoordinatorError, match=message):
            await h.start()
        assert h.runner.calls == [] and h.verifier.gate_calls == []
        assert h.storage.active_runs() == [] and not h.coord.lock.held


async def test_unauthorized_write_is_rejected_at_submission(
    project_config: ProjectConfig, sample_plan: Plan, tmp_path: Path
) -> None:
    plan = with_step(sample_plan, 0, writes=[{"path": "src/other/x.py", "operation": "create"}])
    async with harness(project_config, sample_plan, tmp_path) as h:
        with pytest.raises(CoordinatorError, match="Unauthorized"):
            await h.start(plan)
        assert h.runner.calls == []


async def test_existing_tests_module_checked_at_submission_and_update(
    project_config: ProjectConfig, sample_plan: Plan, tmp_path: Path
) -> None:
    async with harness(project_config, sample_plan, tmp_path) as h:
        # Step 0 cannot reference its own unmaterialized new_tests module as an existing test.
        self_ref = with_step(
            sample_plan, 0, existing_tests=["tests/test_date_range.py::test_reversed_bounds"]
        )
        with pytest.raises(CoordinatorError, match=r"tests/test_date_range\.py"):
            await h.start(self_ref)

        # Step 1 may reference a new_tests module created by step 0.
        chained = with_step(
            sample_plan,
            1,
            existing_tests=[
                *sample_plan.steps[1].existing_tests,
                "tests/test_date_range.py::test_reversed_bounds",
            ],
        )
        h.runner.candidates["listing"] = ["BAD1", "BAD2", "BAD3"]
        run_id = await h.start(chained)
        assert await h.settle(run_id) == RunState.PAUSED

        bad_step0 = chained.steps[0].model_copy(
            update={"existing_tests": ("tests/test_missing.py::test_nope",)}
        )
        with pytest.raises(CoordinatorError, match=r"tests/test_missing\.py"):
            await h.coord.update_plan(
                UpdatePlanRequest(
                    run_id=run_id,
                    expected_revision=1,
                    remaining_steps=(bad_step0, chained.steps[1]),
                    reason="missing existing test",
                )
            )


async def test_no_change_and_duplicate_candidates_are_free(
    project_config: ProjectConfig, sample_plan: Plan, tmp_path: Path
) -> None:
    async with harness(project_config, sample_plan, tmp_path) as h:
        h.runner.candidates["listing"] = [None, "BAD", "BAD", "GOOD"]
        run_id = await h.start()
        assert await h.settle(run_id) == RunState.SUCCEEDED
        outcomes = [r.outcome for r in h.runner.results[:4]]
        assert outcomes == ["no_change", "failed", "failed", "passed"]
        assert "Unchanged candidate" in h.runner.results[2].summary
        listing = h.plan.steps[0].assignment_hash()
        attempts = h.storage.attempts(run_id, listing)
        assert [a.result.outcome for a in attempts] == ["failed", "passed"]
        assert attempts[0].attempt_number == 1 and attempts[0].diff_file_path.exists()
        assert len([c for c in h.verifier.gate_calls if c["step"] == "listing"]) == 2


async def test_third_failure_pauses_and_only_active_revision_grants_attempts(
    project_config: ProjectConfig, sample_plan: Plan, tmp_path: Path
) -> None:
    async with harness(project_config, sample_plan, tmp_path) as h:
        h.runner.candidates["listing"] = ["BAD1", "BAD2", "BAD3", "BAD4"]
        run_id = await h.start()
        assert await h.settle(run_id) == RunState.PAUSED
        status = h.coord.get_status(run_id)
        assert status.pause_reason == PauseReason.MAX_ATTEMPTS_REACHED
        assert status.failed_attempts == 3 and len(h.verifier.gate_calls) == 3
        assert status.current_commit == sample_plan.base_commit
        assert "BAD3" in h.world.files["src/orders_api/service.py"]  # Candidate preserved.

        with pytest.raises(CoordinatorError, match="used all 3 attempts"):
            await h.coord.resume_plan(ResumePlanRequest(run_id=run_id, expected_revision=1))

        renamed = sample_plan.steps[0].model_copy(update={"id": "listing-v2", "references": ()})
        later = sample_plan.steps[1].model_copy(update={"instructions": "Different later work"})
        result = await h.coord.update_plan(
            UpdatePlanRequest(
                run_id=run_id,
                expected_revision=1,
                remaining_steps=(renamed, later),
                reason="rename only",
            )
        )
        assert result.revision == 2 and not result.active_assignment_changed
        assert h.coord.get_status(run_id).failed_attempts == 3
        with pytest.raises(CoordinatorError, match="used all 3 attempts"):
            await h.coord.resume_plan(ResumePlanRequest(run_id=run_id, expected_revision=2))
        with pytest.raises(CoordinatorError, match="Stale revision"):
            await h.coord.update_plan(
                UpdatePlanRequest(
                    run_id=run_id, expected_revision=1, remaining_steps=(renamed,), reason="x"
                )
            )

        revised = renamed.model_copy(update={"instructions": "Use an exclusive upper bound."})
        result = await h.coord.update_plan(
            UpdatePlanRequest(
                run_id=run_id,
                expected_revision=2,
                remaining_steps=(revised, later),
                reason="clarify boundary",
            )
        )
        assert result.active_assignment_changed and result.revision == 3
        assert h.world.resets == [sample_plan.base_commit]
        assert h.world.files["src/orders_api/service.py"].startswith("ORIGINAL")
        archived = list((h.state_dir / "runs" / run_id / "archive").glob("*.diff"))
        assert archived and "BAD3" in archived[0].read_text()
        assert h.coord.get_status(run_id).failed_attempts == 0

        h.runner.candidates["listing-v2"] = ["GOOD"]
        resumed = await h.coord.resume_plan(ResumePlanRequest(run_id=run_id, expected_revision=3))
        assert resumed.state == RunState.PREPARING
        assert resumed.pause_summary is None
        assert await h.settle(run_id) == RunState.SUCCEEDED
        assert len(h.world.run_commits) == 2

        # Restoring the exhausted assignment cannot unlock a fourth attempt for it.
        assert h.storage.failed_count(run_id, sample_plan.steps[0].assignment_hash()) == 3


@pytest.mark.parametrize(
    ("operation", "message"), [("edit", "missing"), ("create", "already exists")]
)
async def test_checkpoint_path_conflict_pauses_before_tests_or_inference(
    project_config: ProjectConfig,
    sample_plan: Plan,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    message: str,
) -> None:
    path = "src/orders_api/target.py"
    plan = with_step(sample_plan, 0, writes=[{"path": path, "operation": operation}])
    async with harness(project_config, plan, tmp_path) as h:
        original = h.world.file_exists

        async def changed_target(repo: Path, commit: str, candidate: str) -> bool:
            if candidate == path:
                # Submission sees a valid target. Step entry sees a conflicting checkpoint.
                return (operation == "create") if h.world.files else (operation == "edit")
            return await original(repo, commit, candidate)

        monkeypatch.setattr(h.world, "file_exists", changed_target)
        run_id = await h.start()
        assert await h.settle(run_id) == RunState.PAUSED
        status = h.coord.get_status(run_id)
        assert status.pause_reason == PauseReason.STEP_ENTRY_ERROR
        assert (
            status.pause_summary
            and path in status.pause_summary
            and message in status.pause_summary
        )
        assert status.failed_attempts == 0 and not h.runner.calls
        assert plan.steps[0].new_tests[0].path not in h.world.files
        stopped = await h.coord.stop_plan(StopPlanRequest(run_id=run_id))
        assert stopped.pause_reason is None and stopped.pause_summary is None


async def test_baseline_and_pre_edit_failures_pause_before_inference(
    project_config: ProjectConfig, sample_plan: Plan, tmp_path: Path
) -> None:
    async with harness(project_config, sample_plan, tmp_path) as h:
        h.verifier.baseline = report(BASELINE_IDS, failing=(BASELINE_IDS[0],))
        run_id = await h.start()
        assert await h.settle(run_id) == RunState.PAUSED
        assert h.coord.get_status(run_id).pause_reason == PauseReason.BASELINE_FAILED
        assert h.runner.calls == []
        await h.coord.stop_plan(StopPlanRequest(run_id=run_id))

        h.verifier.baseline = report(BASELINE_IDS)
        h.verifier.pre_edit_errors = (
            CollectionError(nodeid="tests/test_date_range.py", longrepr="SyntaxError: bad"),
        )
        run_id = await h.start()
        assert await h.settle(run_id) == RunState.PAUSED
        assert h.coord.get_status(run_id).pause_reason == PauseReason.PRE_EDIT_TEST_ERROR
        assert h.runner.calls == []
        await h.coord.stop_plan(StopPlanRequest(run_id=run_id))

        h.verifier.pre_edit_errors = (
            CollectionError(
                nodeid="tests/test_date_range.py",
                longrepr="ImportError: cannot import name 'DateRange' from 'orders_api.schemas'",
            ),
        )
        run_id = await h.start()
        assert await h.settle(run_id) == RunState.SUCCEEDED
        assert h.runner.calls[0]["step"].id == "listing"


async def test_baseline_check_commands_pause_before_inference(
    project_config: ProjectConfig, sample_plan: Plan, tmp_path: Path
) -> None:
    cfg = project_config.model_copy(
        update={
            "docker": project_config.docker.model_copy(
                update={"check_commands": (("ruff", "check", "."),)}
            )
        }
    )
    async with harness(cfg, sample_plan, tmp_path) as h:
        h.verifier.checks_failure = "Check `ruff check .` failed (exit 1):\nsrc/a.py:1:1 UP017"
        run_id = await h.start()
        assert await h.settle(run_id) == RunState.PAUSED
        status = h.coord.get_status(run_id)
        assert status.pause_reason == PauseReason.BASELINE_FAILED
        assert status.pause_summary and "UP017" in status.pause_summary
        assert h.runner.calls == []


async def test_coordinator_passes_per_run_conversation_path(
    project_config: ProjectConfig, sample_plan: Plan, tmp_path: Path
) -> None:
    async with harness(project_config, sample_plan, tmp_path) as h:
        run_id = await h.start()
        assert await h.settle(run_id) == RunState.SUCCEEDED
        paths = [call["conversation_path"] for call in h.runner.calls]
        expected = h.state_dir / "runs" / run_id / "conversation.json"
        assert paths == [expected, expected]


async def test_status_during_run_and_stop_cancels_cleanly(
    project_config: ProjectConfig, sample_plan: Plan, tmp_path: Path
) -> None:
    async with harness(project_config, sample_plan, tmp_path) as h:
        entered = anyio.Event()

        async def hang(step: Step, control: StepControlProtocol) -> None:
            entered.set()
            await anyio.sleep_forever()

        h.runner.custom = hang
        run_id = await h.start()
        with anyio.fail_after(5):
            await entered.wait()
        status = h.coord.get_status(run_id)
        assert status.state == RunState.RUNNING and status.active_step_id == "listing"
        assert "stop_plan" in status.available_actions

        stopped = await h.coord.stop_plan(StopPlanRequest(run_id=run_id, reason="developer"))
        assert stopped.state == RunState.STOPPED and h.verifier.kills == 1
        assert h.world.run_commits == [] and not h.coord.lock.held
        assert (await h.coord.stop_plan(StopPlanRequest(run_id=run_id))).state == RunState.STOPPED
        with pytest.raises(CoordinatorError, match="requires a paused run"):
            await h.coord.resume_plan(ResumePlanRequest(run_id=run_id, expected_revision=1))
        assert h.storage.usage_totals(run_id)["turns"] == 1


async def test_restart_reconciles_commit_without_duplicates(
    project_config: ProjectConfig, sample_plan: Plan, tmp_path: Path
) -> None:
    world = FakeWorld(sample_plan.base_commit)
    storage = Storage(tmp_path / "state" / "specrail.sqlite3")
    async with harness(project_config, sample_plan, tmp_path, world=world, storage=storage) as h:
        world.crash_after_commit = True
        run_id = await h.start()
        assert await h.settle(run_id) == RunState.PAUSED
        run = storage.require_run(run_id)
        assert run.pending_commit is not None and run.current_commit == sample_plan.base_commit
        assert len(world.run_commits) == 1

    # A new process reconciles the recorded commit once, then resumes without recommitting.
    async with harness(project_config, sample_plan, tmp_path, world=world, storage=storage) as h:
        run = storage.require_run(run_id)
        assert run.pending_commit is None and run.current_commit == world.run_commits[0]
        assert run.active_step_index == 1
        await h.coord.resume_plan(ResumePlanRequest(run_id=run_id, expected_revision=1))
        assert await h.settle(run_id) == RunState.SUCCEEDED
        assert len(world.run_commits) == 2
        assert [c["step"].id for c in h.runner.calls] == ["csv"]
    storage.close()


async def test_restart_pauses_interrupted_and_mismatched_runs(
    project_config: ProjectConfig, sample_plan: Plan, tmp_path: Path
) -> None:
    world = FakeWorld(sample_plan.base_commit)
    storage = Storage(tmp_path / "state" / "specrail.sqlite3")
    async with harness(project_config, sample_plan, tmp_path, world=world, storage=storage) as h:
        entered = anyio.Event()

        async def hang(step: Step, control: StepControlProtocol) -> None:
            entered.set()
            await anyio.sleep_forever()

        h.runner.custom = hang
        run_id = await h.start()
        with anyio.fail_after(5):
            await entered.wait()
        assert storage.require_run(run_id).state == RunState.RUNNING
        # Simulate an abrupt exit: the worker vanishes without updating SQLite.
        h.coord._workers.clear()
        h.coord.lock.release()
        storage.update_run(
            run_id,
            pending_commit_json=json.dumps(
                {"parent_sha": "f" * 40, "expected_tree": "t", "step_index": 0}
            ),
        )
    async with harness(project_config, sample_plan, tmp_path, world=world, storage=storage) as h:
        status = h.coord.get_status(run_id)
        assert status.state == RunState.PAUSED
        assert status.pause_reason == PauseReason.RECONCILIATION_MISMATCH
        assert h.coord.lock.held
    storage.close()


async def test_time_budget_pauses_and_resume_requires_extension(
    project_config: ProjectConfig, sample_plan: Plan, tmp_path: Path
) -> None:
    config = project_config.model_copy(update={"budgets": Budgets(step_active_budget_s=1)})
    async with harness(project_config, sample_plan, tmp_path, config=config) as h:
        calls = 0

        async def slow(step: Step, control: StepControlProtocol) -> StepExecutionOutcome | None:
            nonlocal calls
            calls += 1
            if calls == 1:
                await anyio.sleep(30)
            return None

        h.runner.custom = slow
        run_id = await h.start()
        assert await h.settle(run_id) == RunState.PAUSED
        status = h.coord.get_status(run_id)
        assert status.pause_reason == PauseReason.TIME_BUDGET_EXCEEDED
        assert status.active_elapsed_s >= 1
        with pytest.raises(CoordinatorError, match="no active time left"):
            await h.coord.resume_plan(ResumePlanRequest(run_id=run_id, expected_revision=1))
        await h.coord.resume_plan(
            ResumePlanRequest(run_id=run_id, expected_revision=1, extend_budget_s=60)
        )
        assert await h.settle(run_id) == RunState.SUCCEEDED


async def test_infra_failures_pause_without_charging_attempts(
    project_config: ProjectConfig, sample_plan: Plan, tmp_path: Path
) -> None:
    async with harness(project_config, sample_plan, tmp_path) as h:
        h.runner.candidates["listing"] = ["GOOD"]
        h.verifier.gate_override = lambda step: GateResult(
            outcome="passed",
            stage="complete",
            summary="claims a pass without the new module",
            focused=report(list(step.existing_tests)),
            mandatory_ids=frozenset(step.existing_tests),
        )
        run_id = await h.start()
        assert await h.settle(run_id) == RunState.PAUSED
        status = h.coord.get_status(run_id)
        assert status.pause_reason == PauseReason.INFRA_UNAVAILABLE
        assert status.failed_attempts == 0 and h.world.run_commits == []

        h.verifier.gate_override = None
        await h.coord.resume_plan(ResumePlanRequest(run_id=run_id, expected_revision=1))
        assert await h.settle(run_id) == RunState.SUCCEEDED


async def test_worker_exception_pauses_and_preserves_work(
    project_config: ProjectConfig, sample_plan: Plan, tmp_path: Path
) -> None:
    async with harness(project_config, sample_plan, tmp_path) as h:

        async def explode(step: Step, control: StepControlProtocol) -> None:
            h.world.files["src/orders_api/service.py"] = "WIP\n"
            raise ConnectionError("inference endpoint refused connection")

        h.runner.custom = explode
        run_id = await h.start()
        assert await h.settle(run_id) == RunState.PAUSED
        assert h.coord.get_status(run_id).pause_reason == PauseReason.INFRA_UNAVAILABLE
        assert "refused" in (h.coord.get_status(run_id).pause_summary or "")
        assert h.world.files["src/orders_api/service.py"] == "WIP\n"


async def test_resume_passes_prior_attempts_and_failed_count(
    project_config: ProjectConfig, sample_plan: Plan, tmp_path: Path
) -> None:
    async with harness(project_config, sample_plan, tmp_path) as h:
        resumed_call = 0

        async def fail_then_block(
            step: Step, control: StepControlProtocol
        ) -> StepExecutionOutcome | None:
            nonlocal resumed_call
            resumed_call += 1
            if resumed_call == 1:
                h.world.files["src/orders_api/service.py"] = "BAD_WIP sk-abcdefghijklmnopqrstuv\n"
                await control.verify("attempt 1")
                return StepExecutionOutcome(
                    summary="interrupted after attempt 1",
                    pause_reason=PauseReason.INFRA_UNAVAILABLE,
                )
            return None

        h.runner.custom = fail_then_block
        run_id = await h.start()
        assert await h.settle(run_id) == RunState.PAUSED
        assert h.coord.get_status(run_id).failed_attempts == 1

        await h.coord.resume_plan(ResumePlanRequest(run_id=run_id, expected_revision=1))
        assert await h.settle(run_id) == RunState.SUCCEEDED
        resumed = h.runner.calls[1]
        assert resumed["step"].id == "listing"
        assert resumed["failed_attempts"] == 1
        assert len(resumed["prior_attempts"]) == 1
        assert resumed["prior_attempts"][0].outcome == "failed"


async def test_inspect_run_redacts_credentials_without_corrupting_evidence(
    project_config: ProjectConfig, sample_plan: Plan, tmp_path: Path
) -> None:
    async with harness(project_config, sample_plan, tmp_path) as h:
        h.verifier.gate_override = lambda step: GateResult(
            outcome="infra_error",
            stage="focused",
            summary="Authorization: Bearer private-value",
            pause_reason=PauseReason.INFRA_UNAVAILABLE,
            focused=VerificationReport(
                exitstatus=2,
                collected=(),
                collect_errors=(
                    CollectionError(nodeid="tests/a.py", longrepr="token=secret-value"),
                ),
                outcomes={},
            ),
        )
        run_id = await h.start()
        assert await h.settle(run_id) == RunState.PAUSED
        evidence = await h.coord.inspect_run(InspectRunRequest(run_id=run_id))
        attempt = evidence.attempts[0]
        assert attempt.summary == "Authorization: [redacted]"
        assert attempt.focused is not None
        assert attempt.focused.collect_errors[0].longrepr == "token=[redacted]"


async def test_inspect_run_paginates_and_redacts(
    project_config: ProjectConfig, sample_plan: Plan, tmp_path: Path
) -> None:
    async with harness(project_config, sample_plan, tmp_path) as h:
        h.runner.candidates["listing"] = ["\x1b[31mapi_key=sk-abcdefghijklmnopqrstuv\x1b[0m"] * 3
        run_id = await h.start()
        assert await h.settle(run_id) == RunState.PAUSED
        first = await h.coord.inspect_run(InspectRunRequest(run_id=run_id, page_size=2))
        assert first.total_pages > 1 and len(first.diff.splitlines()) == 2
        everything = await h.coord.inspect_run(InspectRunRequest(run_id=run_id, page_size=1000))
        assert "sk-abc" not in everything.diff and "\x1b" not in everything.diff
        assert "[redacted]" in everything.diff
        assert everything.changed_paths == tuple(
            sorted(w.path for w in sample_plan.steps[0].writes)
        )
        assert len(everything.attempts) == 1 and everything.pre_edit_evidence is not None
        assert everything.checkpoint == sample_plan.base_commit
        with pytest.raises(CoordinatorError, match="exceeds"):
            await h.coord.inspect_run(InspectRunRequest(run_id=run_id, page=99))


async def test_inspect_run_retrieves_per_attempt_diffs_and_metadata(
    project_config: ProjectConfig, sample_plan: Plan, tmp_path: Path
) -> None:
    async with harness(project_config, sample_plan, tmp_path) as h:

        async def three_candidates(
            step: Step, control: StepControlProtocol
        ) -> StepExecutionOutcome:
            # Candidate 0 touches only schemas.py; candidate 1 touches schemas+service with secret;
            # candidate 2 touches all step writes and triggers max_attempts_reached.
            h.world.files["src/orders_api/schemas.py"] = "CANDIDATE_0\n"
            await control.verify("attempt 0")
            h.world.files["src/orders_api/service.py"] = (
                "CANDIDATE_1 api_key=sk-abcdefghijklmnopqrstuv\n"
            )
            await control.verify("attempt 1")
            h.world.files["src/orders_api/repository.py"] = "CANDIDATE_2\n"
            result = await control.verify("attempt 2")
            return StepExecutionOutcome(summary=result.summary, pause_reason=result.pause_reason)

        h.runner.custom = three_candidates
        run_id = await h.start()
        assert await h.settle(run_id) == RunState.PAUSED

        default_view = await h.coord.inspect_run(InspectRunRequest(run_id=run_id))
        assert default_view.attempt_index is None
        assert "CANDIDATE_2" in default_view.diff
        assert len(default_view.attempts) == 3
        assert "1 of 3 (2 remaining)" in default_view.attempts[0].summary
        assert "2 of 3 (1 remaining)" in default_view.attempts[1].summary
        assert "3 of 3; the run is paused" in default_view.attempts[2].summary
        assert [d.attempt_index for d in default_view.attempt_diffs] == [0, 1, 2]
        assert default_view.attempt_diffs[0].changed_paths == ("src/orders_api/schemas.py",)
        assert default_view.attempt_diffs[1].changed_paths == (
            "src/orders_api/schemas.py",
            "src/orders_api/service.py",
        )
        assert default_view.attempt_diffs[2].changed_paths == tuple(
            sorted(w.path for w in sample_plan.steps[0].writes)
        )

        a0 = await h.coord.inspect_run(InspectRunRequest(run_id=run_id, attempt_index=0))
        assert a0.attempt_index == 0
        assert a0.changed_paths == ("src/orders_api/schemas.py",)
        assert "CANDIDATE_0" in a0.diff and "CANDIDATE_1" not in a0.diff

        a1 = await h.coord.inspect_run(InspectRunRequest(run_id=run_id, attempt_index=1))
        assert a1.attempt_index == 1
        assert "CANDIDATE_1" in a1.diff and "CANDIDATE_2" not in a1.diff
        assert "sk-abc" not in a1.diff and "[redacted]" in a1.diff
        assert a1.total_pages >= 1 and default_view.attempt_diffs[1].diff_lines == len(
            a1.diff.splitlines()
        )

        with pytest.raises(CoordinatorError, match="out of range"):
            await h.coord.inspect_run(InspectRunRequest(run_id=run_id, attempt_index=3))


async def test_step_control_rejects_use_after_close(
    project_config: ProjectConfig, sample_plan: Plan, tmp_path: Path
) -> None:
    async with harness(project_config, sample_plan, tmp_path) as h:
        captured: list[StepControlProtocol] = []

        async def capture(step: Step, control: StepControlProtocol) -> StepExecutionOutcome:
            captured.append(control)
            return StepExecutionOutcome(summary="gave up without verifying")

        h.runner.custom = capture
        run_id = await h.start()
        assert await h.settle(run_id) == RunState.PAUSED
        assert h.coord.get_status(run_id).pause_reason == PauseReason.AGENT_BLOCKED
        control = captured[0]
        assert isinstance(control, StepControl)
        result = await control.verify("late")
        assert result.outcome == "failed" and "no longer active" in result.summary


# MCP ----------------------------------------------------------------------


async def test_mcp_tools_start_status_and_reject_invalid_plans(
    project_config: ProjectConfig, sample_plan: Plan, tmp_path: Path
) -> None:
    world = FakeWorld(sample_plan.base_commit)
    verifier, runner = FakeVerifier(world), ScriptedRunner(world)
    state_dir = tmp_path / "state"
    storage = Storage(state_dir / "specrail.sqlite3")
    coord = Coordinator(
        project_config,
        storage,
        workspace=world,
        verifier=verifier,
        runner=runner,
        state_dir=state_dir,
        inspector=world,
    )
    release = anyio.Event()

    entered = anyio.Event()

    async def wait_for_release(step: Step, control: StepControlProtocol) -> None:
        entered.set()
        await release.wait()

    runner.before_verify = wait_for_release
    plan_json = json.loads(sample_plan.model_dump_json())
    async with Client(build_server(coord)) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
        assert set(tools) == {
            "start_plan",
            "get_status",
            "inspect_run",
            "stop_plan",
            "update_plan",
            "resume_plan",
        }
        assert "plan" in tools["start_plan"].input_schema["properties"]

        bad = {**plan_json, "schema_version": 2}
        rejected = await client.call_tool("start_plan", {"request_id": "r0", "plan": bad})
        assert rejected.is_error and "schema_version" in json.dumps(rejected.model_dump())
        assert runner.calls == [] and storage.active_runs() == []

        started = await client.call_tool("start_plan", {"request_id": "r1", "plan": plan_json})
        assert not started.is_error and started.structured_content is not None
        run_id = started.structured_content["run_id"]
        with anyio.fail_after(5):
            await entered.wait()
        status = await client.call_tool("get_status", {"run_id": run_id})
        assert status.structured_content is not None
        assert status.structured_content["state"] == "running"

        release.set()
        with anyio.fail_after(10):
            await coord.wait_for_worker(run_id)
        done = await client.call_tool("get_status", {"run_id": run_id})
        assert done.structured_content is not None
        assert done.structured_content["state"] == "succeeded"
        assert len(world.run_commits) == 2

        unknown = await client.call_tool("get_status", {"run_id": "missing"})
        assert unknown.is_error
        stale = await client.call_tool(
            "update_plan",
            {
                "run_id": run_id,
                "expected_revision": 1,
                "remaining_steps": [plan_json["steps"][1]],
                "reason": "x",
            },
        )
        assert stale.is_error and "paused" in json.dumps(stale.model_dump())

        async def blocked(step: Step, control: StepControlProtocol) -> StepExecutionOutcome:
            return StepExecutionOutcome(
                summary="\x1b[31mMissing permission\x1b[0m",
                pause_reason=PauseReason.AGENT_BLOCKED,
                missing_paths=("src/orders_api/adapter.py",),
                evidence="service.py:12 Authorization: Bearer private-value",
            )

        runner.custom = blocked
        started = await client.call_tool("start_plan", {"request_id": "r2", "plan": plan_json})
        assert started.structured_content is not None
        run_id = started.structured_content["run_id"]
        with anyio.fail_after(10):
            await coord.wait_for_worker(run_id)
        paused = await client.call_tool("get_status", {"run_id": run_id})
        assert paused.structured_content is not None
        assert paused.structured_content["pause_reason"] == "agent_blocked"
        summary = paused.structured_content["pause_summary"]
        assert "Missing permission" in summary and "src/orders_api/adapter.py" in summary
        assert "service.py:12" in summary and "[redacted]" in summary
        assert "private-value" not in summary and "\x1b" not in summary

        # Verify inspect_run supports attempt_index over MCP and rejects out-of-range indices.
        async def fail_once(step: Step, control: StepControlProtocol) -> StepExecutionOutcome:
            world.files["src/orders_api/service.py"] = "MCP_ATTEMPT_0\n"
            await control.verify("try once")
            return StepExecutionOutcome(summary="stop", pause_reason=PauseReason.AGENT_BLOCKED)

        await client.call_tool("stop_plan", {"run_id": run_id})
        runner.custom = fail_once
        started = await client.call_tool("start_plan", {"request_id": "r3", "plan": plan_json})
        assert started.structured_content is not None
        run_id = started.structured_content["run_id"]
        with anyio.fail_after(10):
            await coord.wait_for_worker(run_id)
        inspected = await client.call_tool("inspect_run", {"run_id": run_id, "attempt_index": 0})
        assert not inspected.is_error and inspected.structured_content is not None
        assert inspected.structured_content["attempt_index"] == 0
        assert "MCP_ATTEMPT_0" in inspected.structured_content["diff"]
        assert len(inspected.structured_content["attempt_diffs"]) == 1
        bad_attempt = await client.call_tool("inspect_run", {"run_id": run_id, "attempt_index": 1})
        assert bad_attempt.is_error
    storage.close()
