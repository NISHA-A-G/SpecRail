"""Tests for redacted human observability events, live watch rendering, and CLI commands."""

from __future__ import annotations

import io
import json
import os
import stat
import threading
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import anyio
import pytest
from typer.testing import CliRunner

from specrail.agent import Agent, LocalStepControl
from specrail.cli import QUALIFY_STEP, app
from specrail.config import DockerConfig, InferenceConfig, ProjectConfig
from specrail.coordinator import Coordinator
from specrail.events import (
    MAX_EVENT_TEXT,
    EventKind,
    JsonlEventSink,
    MemoryEventSink,
    RunEvent,
    summarize_report,
)
from specrail.inference import Completion, InferenceClient, Message, ToolCall
from specrail.protocols import StepControlProtocol
from specrail.schemas import (
    CaseResult,
    CollectionError,
    Fact,
    GateResult,
    NewTestModule,
    PauseReason,
    PhaseResult,
    Plan,
    RunState,
    StartPlanRequest,
    Step,
    StepExecutionOutcome,
    VerificationReport,
    WriteOperation,
    WritePermission,
)
from specrail.storage import Storage
from specrail.verifier import RunnerResult, Verifier
from specrail.watch import EventRenderer, list_runs, resolve_run, watch_run
from specrail.workspace import Workspace, run_git


def _make_config(repo: Path) -> ProjectConfig:
    return ProjectConfig(
        project_name="demo_app",
        repo_path=repo,
        allowed_source_roots=("src/demo_app",),
        protected_test_roots=("tests",),
        protected_extra_paths=("pyproject.toml",),
        docker=DockerConfig(
            image="demo-test:latest",
            python_import_paths=("src",),
            verify_import_module="demo_app",
        ),
        inference=InferenceConfig(
            base_url="http://127.0.0.1:9/v1",
            api_key="sk-secret-value-1234567890",  # type: ignore[arg-type]
            model_id="local-coder",
            context_window=32768,
        ),
    )


async def _init_demo_repo(tmp_path: Path) -> tuple[ProjectConfig, Path, str]:
    repo = tmp_path / "demo_repo"
    (repo / "src/demo_app").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    (repo / "pyproject.toml").write_text("[project]\nname='demo_app'\n", encoding="utf-8")
    (repo / "src/demo_app/__init__.py").write_text("", encoding="utf-8")
    (repo / "src/demo_app/math_ops.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8"
    )
    (repo / "tests/test_math.py").write_text(
        "from demo_app.math_ops import add\n\ndef test_add():\n    assert add(1, 2) == 3\n",
        encoding="utf-8",
    )

    await run_git(repo, "init", "--quiet", "--initial-branch=main")
    await run_git(repo, "config", "core.autocrlf", "false")
    await run_git(repo, "add", "--all")
    await run_git(
        repo,
        "-c",
        "user.name=Tester",
        "-c",
        "user.email=tester@example.com",
        "commit",
        "--quiet",
        "-m",
        "baseline",
    )
    base = (await run_git(repo, "rev-parse", "HEAD")).strip()
    return _make_config(repo), repo, base


def _passing_report(*nodeids: str) -> VerificationReport:
    ok = PhaseResult(outcome="passed", duration=0.05)
    return VerificationReport(
        exitstatus=0,
        collected=tuple(nodeids),
        collect_errors=(),
        outcomes={n: CaseResult(phases={"setup": ok, "call": ok, "teardown": ok}) for n in nodeids},
    )


def _failing_report(passing: tuple[str, ...], failing: str, msg: str) -> VerificationReport:
    ok = PhaseResult(outcome="passed", duration=0.05)
    bad = PhaseResult(outcome="failed", duration=0.02, longrepr=f"tests/t.py:4:\nE   {msg}")
    outcomes = {n: CaseResult(phases={"setup": ok, "call": ok, "teardown": ok}) for n in passing}
    outcomes[failing] = CaseResult(phases={"setup": ok, "call": bad, "teardown": ok})
    return VerificationReport(
        exitstatus=1,
        collected=(*passing, failing),
        collect_errors=(),
        outcomes=outcomes,
    )


# ---------------------------------------------------------------- event sink & redaction


def test_jsonl_sink_redacts_bounds_and_continues_sequence(tmp_path: Path) -> None:
    events_path = tmp_path / "runs/r1/events.jsonl"
    secrets = ("super-secret-value",)
    sink1 = JsonlEventSink(events_path, run_id="r1", secrets=secrets)
    sink1.emit(
        EventKind.AGENT_NOTICE,
        step_id="s1",
        notice="\x1b[31mapi_key=hunter2 super-secret-value\x1b[0m",
        huge="x" * (MAX_EVENT_TEXT + 500),
    )
    sink1.emit(
        EventKind.RUN_PAUSED, reason="agent_blocked", summary="token: abc sk-0123456789abcdef01"
    )

    sink2 = JsonlEventSink(events_path, run_id="r1", secrets=secrets)
    sink2.emit(EventKind.RUN_STOPPED, reason="done", commit="a" * 40)

    lines = events_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 3
    parsed = [RunEvent.model_validate_json(line) for line in lines]
    assert [e.seq for e in parsed] == [1, 2, 3]
    raw_text = events_path.read_text(encoding="utf-8")
    for leaked in ("hunter2", "super-secret-value", "sk-0123456789abcdef01", "\x1b"):
        assert leaked not in raw_text
    assert len(str(parsed[0].data["huge"])) == MAX_EVENT_TEXT
    if os.name == "posix":
        assert stat.S_IMODE(events_path.stat().st_mode) == 0o600


def test_summarize_report_extracts_counts_and_concise_failures() -> None:
    ok = PhaseResult(outcome="passed", duration=0.01)
    skip = PhaseResult(outcome="skipped", duration=0.0, longrepr="skipped")
    fail = PhaseResult(
        outcome="failed",
        duration=0.02,
        longrepr="tests/t.py:9: in test_bad\n    assert 1 == 2\nE   AssertionError: assert 1 == 2",
    )
    report = VerificationReport(
        exitstatus=1,
        collected=("tests/t.py::test_ok", "tests/t.py::test_skip", "tests/t.py::test_bad"),
        collect_errors=(CollectionError(nodeid="tests/broken.py", longrepr="SyntaxError: bad"),),
        outcomes={
            "tests/t.py::test_ok": CaseResult(phases={"setup": ok, "call": ok, "teardown": ok}),
            "tests/t.py::test_skip": CaseResult(phases={"setup": skip, "call": ok, "teardown": ok}),
            "tests/t.py::test_bad": CaseResult(phases={"setup": ok, "call": fail, "teardown": ok}),
        },
    )
    summary = summarize_report(
        "focused",
        report,
        mandatory=frozenset({"tests/t.py::test_ok", "tests/t.py::test_bad"}),
        duration_s=1.234,
    )
    assert summary["passed"] == 1
    assert summary["failed"] == 1
    assert summary["skipped"] == 1
    assert summary["duration_s"] == 1.23
    assert summary["failing_cases"][0]["summary"] == "AssertionError: assert 1 == 2"
    assert summary["mandatory_cases"] == [
        {"nodeid": "tests/t.py::test_bad", "passed": False},
        {"nodeid": "tests/t.py::test_ok", "passed": True},
    ]
    assert summary["collect_errors"][0]["nodeid"] == "tests/broken.py"


# ---------------------------------------------------------------- agent + tools + verifier events


class _ScriptedClient(InferenceClient):
    def __init__(self, config: ProjectConfig, script: list[Completion]) -> None:
        self.config = config.inference
        self.script = list(script)

    async def complete(
        self, messages: list[Message], tools: list[dict[str, Any]] | None = None
    ) -> Completion:
        return self.script.pop(0)


class _FakeRunner:
    def __init__(self, worktree: Path, new_test_path: str) -> None:
        self.worktree = worktree
        self.new_test_path = new_test_path

    async def run(self, snapshot: Path, nodeids: Sequence[str]) -> RunnerResult:
        src = (snapshot / "src/demo_app/math_ops.py").read_text(encoding="utf-8")
        has_mul = "def mul(" in src
        base_id = "tests/test_math.py::test_add"
        new_id = f"{self.new_test_path}::test_mul"
        if nodeids:
            if has_mul:
                rep = _passing_report(base_id, new_id)
            else:
                rep = _failing_report((base_id,), new_id, "AssertionError: missing mul")
        else:
            rep = _passing_report(base_id, new_id)
        return RunnerResult(rep, rep.exitstatus, False, "")

    async def kill(self) -> None:
        return None


async def test_agent_and_verifier_emit_structured_turn_tool_edit_and_test_events(
    tmp_path: Path,
) -> None:
    cfg, repo, base = await _init_demo_repo(tmp_path)
    workspace = Workspace(cfg)
    worktree = await workspace.create_worktree(repo, base, "specrail/evt", tmp_path / "wt")
    step = Step(
        id="mul",
        objective="Add mul(a, b) function.",
        instructions="Define mul(a, b) -> int in math_ops.py.",
        writes=(WritePermission(path="src/demo_app/math_ops.py", operation=WriteOperation.EDIT),),
        existing_tests=("tests/test_math.py::test_add",),
        new_tests=(
            NewTestModule(
                path="tests/test_mul.py",
                content="from demo_app.math_ops import mul\n\ndef test_mul():\n    assert mul(2, 3) == 6\n",
            ),
        ),
    )
    await workspace.materialize_new_tests(worktree, step)
    sink = MemoryEventSink(run_id="demo-run")
    verifier = Verifier(cfg, runner=_FakeRunner(worktree, "tests/test_mul.py"), workspace=workspace)
    control = LocalStepControl(
        verifier=verifier,
        workspace=workspace,
        worktree=worktree,
        step=step,
        protected_hashes=await workspace.snapshot_protected_hashes(worktree),
        baseline_passed=frozenset({"tests/test_math.py::test_add"}),
        checkpoint=base,
        event_sink=sink,
    )
    script = [
        Completion("Looking.", [], "stop", 50, 10, 15, True),
        Completion(
            "",
            [
                ToolCall("c1", "search", json.dumps({"query": "add"})),
                ToolCall("c2", "read", json.dumps({"path": "src/demo_app/math_ops.py"})),
            ],
            "tool_calls",
            80,
            20,
            25,
            True,
        ),
        Completion(
            "",
            [
                ToolCall(
                    "c3",
                    "edit",
                    json.dumps(
                        {
                            "path": "src/demo_app/math_ops.py",
                            "operation": "edit",
                            "edits": [
                                {
                                    "old_str": "    return a + b\n",
                                    "new_str": "    return a + b\n\ndef mul(a: int, b: int) -> int:\n    return a * b\n",
                                }
                            ],
                        }
                    ),
                ),
                ToolCall("c4", "verify", json.dumps({"summary": "added mul"})),
            ],
            "tool_calls",
            120,
            30,
            35,
            True,
        ),
    ]
    pre_edit = _passing_report("tests/test_math.py::test_add")
    outcome = await Agent(cfg, client=_ScriptedClient(cfg, script), workspace=workspace).run_step(
        "demo-run", "Add mul", (), control, step, worktree, "", pre_edit, 120.0
    )
    assert outcome.pause_reason is None

    kinds = [e.kind for e in sink.events]
    assert EventKind.STEP_STARTED in kinds
    assert EventKind.AGENT_NOTICE in kinds
    assert EventKind.LLM_WAITING in kinds
    assert EventKind.LLM_RESPONDED in kinds
    assert EventKind.TOOL_STARTED in kinds
    assert EventKind.TOOL_FINISHED in kinds
    assert EventKind.VERIFY_STAGE in kinds
    assert EventKind.TEST_SUMMARY in kinds
    assert EventKind.VERIFY_FINISHED in kinds

    edit_ev = next(
        e for e in sink.events if e.kind == EventKind.TOOL_FINISHED and e.data.get("tool") == "edit"
    )
    assert edit_ev.data["added_lines"] == 3
    assert edit_ev.data["removed_lines"] == 0
    assert edit_ev.data["modified_files"] == ["src/demo_app/math_ops.py"]
    assert "def mul" in str(edit_ev.data["diff"])

    focused = next(
        e
        for e in sink.events
        if e.kind == EventKind.TEST_SUMMARY and e.data.get("stage") == "focused"
    )
    assert focused.data["passed"] == 2
    assert focused.data["failed"] == 0


# ---------------------------------------------------------------- coordinator + watch_run + CLI


class _CoordWorld:
    def __init__(self, base: str) -> None:
        self.base = base
        self.commits: dict[str, dict[str, str]] = {
            base: {
                "src/demo_app/math_ops.py": "def add(a, b): return a + b\n",
                "tests/test_math.py": "def test_add(): pass\n",
            }
        }
        self.parents: dict[str, str] = {base: "0" * 40}
        self.head = base
        self.files: dict[str, str] = {}
        self.staged: dict[str, str] | None = None

    async def verify_clean_checkout(self, repo_path: Path) -> list[str]:
        return []

    async def create_worktree(
        self, repo_path: Path, base_commit: str, branch: str, dest: Path
    ) -> Path:
        self.files = dict(self.commits[base_commit])
        self.head = base_commit
        await anyio.Path(dest).mkdir(parents=True, exist_ok=True)
        return dest

    async def materialize_new_tests(self, worktree: Path, step: Step) -> dict[str, str]:
        for t in step.new_tests:
            self.files[t.path] = t.content
        return {t.path: "h" for t in step.new_tests}

    async def snapshot_protected_hashes(self, worktree: Path) -> dict[str, str]:
        return {p: "h" for p in self.files if p.startswith("tests/")}

    async def compute_candidate_hash(
        self, worktree: Path, allowed_paths: tuple[str, ...]
    ) -> tuple[str, list[str]]:
        head = self.commits[self.head]
        changed = sorted(p for p in allowed_paths if self.files.get(p) != head.get(p))
        return f"cand-{len(changed)}", changed

    async def get_diff(self, worktree: Path, base_commit: str, path: str | None = None) -> str:
        return "--- a/src/demo_app/math_ops.py\n+++ b/src/demo_app/math_ops.py\n+def mul(): pass\n"

    async def reset_to_commit(self, worktree: Path, commit_sha: str) -> None:
        self.files = dict(self.commits[commit_sha])
        self.head = commit_sha

    async def stage_and_write_tree(self, worktree: Path, paths: list[str]) -> str:
        self.staged = {**self.commits[self.head], **{p: self.files[p] for p in paths}}
        return "tree123"

    async def commit_staged(self, worktree: Path, message: str) -> str:
        sha = "b" * 40
        assert self.staged is not None
        self.commits[sha] = self.staged
        self.parents[sha] = self.head
        self.head, self.staged = sha, None
        return sha

    async def inspect_head_tree_and_parent(self, worktree: Path) -> tuple[str, str, str]:
        return self.head, "tree123", self.parents[self.head]

    async def remove_worktree(self, repo_path: Path, worktree: Path) -> None:
        return None

    async def commit_exists(self, repo: Path, sha: str) -> bool:
        return sha in self.commits

    async def file_exists(self, repo: Path, commit: str, path: str) -> bool:
        return path in self.commits.get(commit, {})


class _CoordVerifier:
    async def run_baseline(self, worktree: Path) -> VerificationReport:
        return _passing_report("tests/test_math.py::test_add")

    async def run_pre_edit(self, worktree: Path, step: Step) -> VerificationReport:
        return _passing_report("tests/test_math.py::test_add")

    async def run_gate(
        self,
        worktree: Path,
        step: Step,
        protected_hashes: dict[str, str],
        baseline_passed: frozenset[str],
        accepted_mandatory: frozenset[str],
        last_checkpoint_commit: str,
    ) -> GateResult:
        ids = frozenset([*step.existing_tests, *(f"{t.path}::test_case" for t in step.new_tests)])
        return GateResult(
            outcome="passed",
            stage="complete",
            summary="all checks passed",
            focused=_passing_report(*ids),
            regression=_passing_report(*ids),
            mandatory_ids=ids,
        )

    async def kill_active_container(self) -> None:
        return None


class _CoordRunner:
    def __init__(self, world: _CoordWorld) -> None:
        self.world = world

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
        self.world.files["src/demo_app/math_ops.py"] = (
            "def add(a, b): return a + b\ndef mul(): pass\n"
        )
        gate = await control.verify("implemented mul")
        assert gate.outcome == "passed"
        return StepExecutionOutcome(summary="done")


async def test_coordinator_writes_events_jsonl_and_watch_renders_clean_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    cfg = _make_config(repo)
    state_dir = tmp_path / "state"
    storage = Storage(state_dir / "specrail.sqlite3")
    base = "a" * 40
    world = _CoordWorld(base)
    coord = Coordinator(
        cfg,
        storage,
        workspace=world,
        verifier=_CoordVerifier(),
        runner=_CoordRunner(world),
        state_dir=state_dir,
        inspector=world,
    )
    plan = Plan(
        schema_version=1,
        base_commit=base,
        goal="Add mul function cleanly.",
        steps=(
            Step(
                id="mul-step",
                objective="Implement mul().",
                instructions="Add mul.",
                writes=(
                    WritePermission(path="src/demo_app/math_ops.py", operation=WriteOperation.EDIT),
                ),
                existing_tests=("tests/test_math.py::test_add",),
            ),
        ),
    )
    async with anyio.create_task_group() as tg:
        coord.bind(tg)
        started = await coord.start_plan(StartPlanRequest(request_id="req-1", plan=plan))
        await coord.wait_for_worker(started.run_id)
        status = coord.get_status(started.run_id)
        assert status.state == RunState.SUCCEEDED

    events_file = state_dir / "runs" / started.run_id / "events.jsonl"
    assert events_file.exists()
    events = [RunEvent.model_validate_json(line) for line in events_file.read_text().splitlines()]
    assert events[0].kind == EventKind.RUN_STARTED
    assert events[-1].kind == EventKind.RUN_SUCCEEDED
    assert any(e.kind == EventKind.STEP_COMMITTED for e in events)
    assert "sk-secret-value-1234567890" not in events_file.read_text()

    buf = io.StringIO()
    renderer = EventRenderer(buf, color=False, diffs=True, verbose=True)
    rc = watch_run(state_dir, renderer, run_id=started.run_id[:8], wait=False)
    assert rc == 0
    output = buf.getvalue()
    assert "Add mul function cleanly." in output
    assert "BASELINE" in output and "1/1 passed" in output
    assert "STEP 1/1 [mul-step]" in output
    assert "COMMITTED" in output
    assert "SUCCEEDED" in output

    # CLI integration: `specrail runs` and `specrail watch` on empty state vs populated state
    runner = CliRunner()
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "empty_xdg"))
    res_empty = runner.invoke(app, ["runs"])
    assert res_empty.exit_code == 0
    assert "No SpecRail runs recorded yet." in res_empty.stdout

    res_missing = runner.invoke(app, ["watch", "--no-wait"])
    assert res_missing.exit_code == 1
    assert "No matching SpecRail run found." in res_missing.stdout

    raw_missing = runner.invoke(app, ["watch", "--no-wait", "--raw"])
    assert raw_missing.exit_code == 1
    assert raw_missing.stdout == ""
    assert "No matching" in raw_missing.stderr

    # Now point XDG_STATE_HOME so default_state_dir() == state_dir (via symlink/parent)
    xdg_populated = tmp_path / "xdg_pop"
    xdg_populated.mkdir()
    (xdg_populated / "specrail").symlink_to(state_dir)
    monkeypatch.setenv("XDG_STATE_HOME", str(xdg_populated))
    monkeypatch.setenv("COLUMNS", "40")
    res_runs = runner.invoke(app, ["runs"])
    assert res_runs.exit_code == 0
    assert max(map(len, res_runs.stdout.splitlines())) <= 40
    assert started.run_id[:8] in res_runs.stdout
    assert "succeeded" in res_runs.stdout

    res_watch = runner.invoke(app, ["watch", "--last", "--no-color"])
    assert res_watch.exit_code == 0
    assert "STEP 1/1 [mul-step]" in res_watch.stdout
    assert "SUCCEEDED" in res_watch.stdout
    redirected = runner.invoke(app, ["watch", "--last", "--dashboard", "--no-color"])
    assert redirected.exit_code == 0
    assert redirected.stdout == res_watch.stdout
    raw = runner.invoke(app, ["watch", "--last", "--raw"])
    assert raw.exit_code == 0
    assert [RunEvent.model_validate_json(line) for line in raw.stdout.splitlines()] == events

    storage.close()


def test_watch_run_streams_live_updates_and_resolves_prefixes(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    storage = Storage(state_dir / "specrail.sqlite3")
    repo = tmp_path / "proj"
    repo.mkdir()
    base = "a" * 40
    plan = Plan(
        schema_version=1,
        base_commit=base,
        goal="Stream live events",
        steps=(
            Step(
                id="s1",
                objective="Do work",
                instructions="Edit mod.py",
                writes=(
                    WritePermission(path="src/demo_app/mod.py", operation=WriteOperation.EDIT),
                ),
                existing_tests=("tests/test_math.py::test_add",),
            ),
        ),
    )

    sink_ready = threading.Event()
    run_id = "1234567890abcdef1234567890abcdef"
    storage.create_run(
        run_id=run_id,
        request_id="req-live",
        plan_digest="d",
        repo_path=repo,
        branch_name="specrail/12345678-s1",
        worktree_path=state_dir / "worktrees" / run_id,
        plan=plan,
    )
    events_path = state_dir / "runs" / run_id / "events.jsonl"
    sink = JsonlEventSink(events_path, run_id=run_id)
    sink.emit(EventKind.RUN_STARTED, branch="specrail/12345678-s1", goal=plan.goal, total_steps=1)

    def producer() -> None:
        sink_ready.wait(timeout=2.0)
        time.sleep(0.05)
        storage.set_state(run_id, RunState.RUNNING)
        sink.emit(
            EventKind.LLM_WAITING, step_id="s1", turn=1, estimated_tokens=1200, context_limit=26000
        )
        sink.emit(
            EventKind.LLM_RESPONDED,
            step_id="s1",
            turn=1,
            duration_ms=400,
            prompt_tokens=1200,
            completion_tokens=45,
            tool_calls=1,
        )
        sink.emit(
            EventKind.TOOL_FINISHED,
            step_id="s1",
            turn=1,
            call_id="c1",
            tool="edit",
            duration_ms=5,
            ok=True,
            edited=True,
            path="src/demo_app/mod.py",
            operation="edit",
            added_lines=2,
            removed_lines=1,
            modified_files=["src/demo_app/mod.py"],
            diff="--- a/src/demo_app/mod.py\n+++ b/src/demo_app/mod.py\n@@ -1 +1,2 @@\n-x = 1\n+x = 2\n+y = 3\n",
        )
        sink.emit(EventKind.RUN_SUCCEEDED, branch="specrail/12345678-s1", commit=base)
        storage.set_state(run_id, RunState.SUCCEEDED)

    thread = threading.Thread(target=producer, daemon=True)
    thread.start()
    sink_ready.set()

    buf = io.StringIO()
    rc = watch_run(
        state_dir,
        EventRenderer(buf, color=False, diffs=True),
        poll_interval_s=0.02,
    )
    thread.join(timeout=3.0)
    assert rc == 0
    rendered = buf.getvalue()
    assert "Turn 1" in rendered
    assert "src/demo_app/mod.py (edit)" in rendered
    assert "+y = 3" in rendered
    assert "SUCCEEDED" in rendered

    # Test resolve_run & list_runs
    assert len(list_runs(state_dir)) == 1
    assert resolve_run(state_dir, "12345678") is not None
    assert resolve_run(state_dir, last=True) is not None
    with pytest.raises(LookupError, match="No run matching"):
        resolve_run(state_dir, "deadbeef")

    # Test paused run with follow=False exits cleanly
    storage.create_run(
        run_id="abcdef1234567890abcdef1234567890",
        request_id="req-paused",
        plan_digest="d2",
        repo_path=repo,
        branch_name="specrail/abcdef12-s1",
        worktree_path=state_dir / "worktrees" / "p2",
        plan=plan,
    )
    storage.set_state(
        "abcdef1234567890abcdef1234567890",
        RunState.PAUSED,
        pause_reason=PauseReason.AGENT_BLOCKED,
        pause_summary="Need extra file",
    )
    buf2 = io.StringIO()
    assert (
        watch_run(
            state_dir,
            EventRenderer(buf2, color=False),
            run_id="abcdef12",
            follow=False,
            poll_interval_s=0.01,
        )
        == 0
    )
    assert "PAUSED" in buf2.getvalue() and "No events recorded" in buf2.getvalue()
    with pytest.raises(LookupError):
        resolve_run(state_dir, "abcdef%")
    storage.close()


def test_qualify_step_smoke_imports_and_help() -> None:
    runner = CliRunner()
    assert runner.invoke(app, ["watch", "--help"]).exit_code == 0
    assert runner.invoke(app, ["runs", "--help"]).exit_code == 0
    assert QUALIFY_STEP.id == "qualify-min-total"


def test_renderer_formats_failed_tests_and_raw_mode() -> None:
    raw_buf = io.StringIO()
    raw_renderer = EventRenderer(raw_buf, raw=True)
    ev = RunEvent(
        ts="2026-12-16T10:00:00.000+00:00",
        seq=1,
        run_id="r1",
        step_id="s1",
        kind=EventKind.TEST_SUMMARY,
        data={
            "stage": "focused",
            "exitstatus": 1,
            "collected": 2,
            "passed": 1,
            "failed": 1,
            "skipped": 0,
            "duration_s": 0.42,
            "mandatory_cases": [
                {"nodeid": "tests/t.py::test_ok", "passed": True},
                {"nodeid": "tests/t.py::test_bad", "passed": False},
            ],
            "failing_cases": [
                {
                    "nodeid": "tests/t.py::test_bad",
                    "when": "call",
                    "summary": "AssertionError: 1 != 2",
                    "detail": "traceback line 1\ntraceback line 2",
                }
            ],
            "collect_errors": [],
        },
    )
    raw_renderer.render(ev)
    assert RunEvent.model_validate_json(raw_buf.getvalue().strip()) == ev

    pretty_buf = io.StringIO()
    pretty = EventRenderer(pretty_buf, color=False, verbose=True)
    pretty.render(ev)
    text = pretty_buf.getvalue()
    assert "1/2 passed, 1 failed" in text
    assert "tests/t.py::test_ok" in text
    assert "tests/t.py::test_bad" in text
    assert "AssertionError: 1 != 2" in text
    assert "traceback line 1" in text

    checks_buf = io.StringIO()
    checks_renderer = EventRenderer(checks_buf, color=False)
    check_events: tuple[dict[str, Any], ...] = (
        {"stage": "checks", "status": "started", "commands": ["ruff check ."]},
        {"stage": "checks", "status": "passed", "commands": 1},
        {"stage": "checks", "status": "failed", "summary": "Check `ruff check .` failed"},
    )
    for seq, data in enumerate(check_events, start=1):
        checks_renderer.render(
            RunEvent(
                ts="2026-12-16T10:00:00.000+00:00",
                seq=seq,
                run_id="r1",
                step_id="s1",
                kind=EventKind.VERIFY_STAGE,
                data=data,
            )
        )
    rendered_checks = checks_buf.getvalue()
    assert "running 1 project check(s)" in rendered_checks
    assert "project checks OK" in rendered_checks
    assert "FAILED: Check `ruff check .` failed" in rendered_checks


def test_event_sinks_share_sequence_and_redaction(tmp_path: Path) -> None:
    from specrail.events import CallbackEventSink

    received: list[RunEvent] = []
    path = tmp_path / "events.jsonl"
    secrets = ("private-value",)
    memory = MemoryEventSink(run_id="demo", secrets=secrets)
    callback = CallbackEventSink(received.append, run_id="demo", secrets=secrets)
    disk = JsonlEventSink(path, run_id="demo", secrets=secrets)
    for sink in (memory, callback, disk):
        for step in ("a", "b"):
            sink.emit(EventKind.STEP_STARTED, step_id=step, objective="hide private-value")
    for events in (
        memory.events,
        received,
        [RunEvent.model_validate_json(line) for line in path.read_text().splitlines()],
    ):
        assert [(e.seq, e.step_id, e.data["objective"]) for e in events] == [
            (1, "a", "hide [redacted]"),
            (2, "b", "hide [redacted]"),
        ]


def test_history_prefers_current_repo_and_honors_explicit_scope(
    tmp_path: Path, sample_plan: Plan
) -> None:
    storage = Storage(tmp_path / "specrail.sqlite3")
    try:
        for name in ("first", "second"):
            storage.create_run(
                run_id=name,
                request_id=name,
                plan_digest=name,
                repo_path=tmp_path / name,
                branch_name="specrail/" + name,
                worktree_path=tmp_path / "worktrees" / name,
                plan=sample_plan,
            )
        storage.set_state("first", RunState.STOPPED, stop_reason="done")
        first = resolve_run(tmp_path, "first")
        second = resolve_run(tmp_path, "second")
        assert first and second
        assert first.steps == tuple(s.id for s in sample_plan.steps)
        assert resolve_run(tmp_path, preferred_repo=tmp_path / "first") == second
        assert resolve_run(tmp_path, repo_path=tmp_path / "first") is None
        assert resolve_run(tmp_path, last=True, preferred_repo=tmp_path / "first") == first
        assert resolve_run(tmp_path, last=True, repo_path=tmp_path / "missing") is None
        assert list_runs(tmp_path, repo_path=tmp_path / "second") == [second]
    finally:
        storage.close()
