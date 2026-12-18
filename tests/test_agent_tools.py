"""Agent loop, tool guards and inference parsing. No model, Docker or network required."""

from __future__ import annotations

import asyncio
import copy
import json
import os
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import httpx2
import openai
import pytest
from pydantic import SecretStr

from specrail.agent import (
    SYSTEM_PROMPT,
    Agent,
    Conversation,
    LocalStepControl,
    _sanitize_messages,
    build_brief,
)
from specrail.cli import QUALIFY_STEP, RECOVERY_TEST
from specrail.config import ProjectConfig, context_limits
from specrail.inference import Completion, InferenceClient, InferenceError, Message, ToolCall
from specrail.schemas import (
    CaseResult,
    GateResult,
    NewTestModule,
    PauseReason,
    PhaseResult,
    Step,
    UsageEvent,
    VerificationReport,
    WriteOperation,
    WritePermission,
)
from specrail.tools import TOOL_SPECS, ToolContext, ToolDispatcher, describe_gate, is_excluded
from specrail.verifier import Verifier
from test_workspace_verifier import (
    MIN_TOTAL_IMPLEMENTATION,
    HostRunner,
    make_config,
    make_worktree,
)

EMPTY_REPORT = VerificationReport(exitstatus=0, collected=(), collect_errors=(), outcomes={})

# ---------------------------------------------------------------- fakes


class NullControl:
    def __init__(self) -> None:
        self.usage: list[UsageEvent] = []
        self.verifies = 0

    async def verify(self, summary: str) -> GateResult:
        self.verifies += 1
        return GateResult(outcome="no_change", stage="scope", summary="none")

    async def record_usage(self, event: UsageEvent) -> None:
        self.usage.append(event)


_ids = iter(range(1_000_000))


def call(name: str, **arguments: Any) -> Completion:
    return calls((name, arguments))


def calls(*items: tuple[str, dict[str, Any]]) -> Completion:
    return Completion(
        content="",
        tool_calls=[ToolCall(f"call_{next(_ids)}", n, json.dumps(a)) for n, a in items],
        finish_reason="tool_calls",
        prompt_tokens=100,
        completion_tokens=10,
        duration_ms=5,
        usage_reported=True,
    )


def prose(text: str) -> Completion:
    return Completion(text, [], "stop", 100, 10, 5, True)


Script = list[Completion | Callable[[list[Message]], Completion] | Exception]


class ScriptedClient(InferenceClient):
    def __init__(self, config: ProjectConfig, script: Script) -> None:
        self.config = config.inference
        self.script = list(script)
        self.requests: list[list[Message]] = []

    async def complete(
        self, messages: list[Message], tools: list[dict[str, Any]] | None = None
    ) -> Completion:
        self.requests.append(copy.deepcopy(messages))
        if not self.script:
            raise AssertionError("model script exhausted")
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item(messages) if callable(item) else item


async def dispatcher_for(
    tmp_path: Path, step: Step = QUALIFY_STEP
) -> tuple[ToolDispatcher, Path, ProjectConfig]:
    cfg, workspace, worktree, base = await make_worktree(tmp_path)
    await workspace.materialize_new_tests(worktree, step)
    ctx = ToolContext(cfg, workspace, worktree, step, base, NullControl())
    return ToolDispatcher(ctx), worktree, cfg


def edit_args(rel: str, *pairs: tuple[str, str]) -> dict[str, Any]:
    return {
        "path": rel,
        "operation": "edit",
        "edits": [{"old_str": old, "new_str": new} for old, new in pairs],
    }


# ---------------------------------------------------------------- tool guards


async def test_protected_and_undeclared_writes_are_rejected(tmp_path: Path) -> None:
    tools, worktree, _ = await dispatcher_for(tmp_path)
    before = {
        p: p.read_bytes() for p in worktree.rglob("*") if p.is_file() and ".git" not in p.parts
    }
    attempts = [
        edit_args("tests/test_orders.py", ("def", "def ")),
        {"path": "tests/test_qualify_min_total.py", "operation": "create", "content": "x=1\n"},
        {"path": "../escape.py", "operation": "create", "content": "x=1\n"},
        {"path": "/etc/passwd", "operation": "create", "content": "x=1\n"},
        edit_args("src/orders_api/time_utils.py", ("UTC", "UTC ")),
        edit_args("pyproject.toml", ("[project]", "[tool]")),
        {"path": "src/orders_api/new.py", "operation": "create", "content": "x=1\n"},
        {"path": "src/orders_api/service.py", "operation": "create", "content": "x=1\n"},
    ]
    for args in attempts:
        result = await tools.dispatch("edit", json.dumps(args))
        assert result.error and not result.edited, args
    after = {
        p: p.read_bytes() for p in worktree.rglob("*") if p.is_file() and ".git" not in p.parts
    }
    assert after == before
    assert not (tmp_path / "escape.py").exists()


async def test_symlink_escape_is_rejected(tmp_path: Path) -> None:
    outside = tmp_path / "outside.py"
    outside.write_text("secret = 1\n")
    step = QUALIFY_STEP.model_copy(
        update={
            "writes": (
                WritePermission(path="src/orders_api/link.py", operation=WriteOperation.CREATE),
            )
        }
    )
    tools, worktree, _ = await dispatcher_for(tmp_path, step)
    try:
        os.symlink(outside, worktree / "src/orders_api/link.py")
    except OSError:
        pytest.skip("symlinks unavailable on this host")
    result = await tools.dispatch(
        "edit",
        json.dumps({"path": "src/orders_api/link.py", "operation": "create", "content": "x"}),
    )
    assert result.error
    read = await tools.dispatch("read", json.dumps({"path": "src/orders_api/link.py"}))
    assert read.error and "secret" not in read.content
    assert outside.read_text() == "secret = 1\n"


async def test_edit_batches_are_all_or_nothing(tmp_path: Path) -> None:
    tools, worktree, _ = await dispatcher_for(tmp_path)
    target = worktree / "src/orders_api/service.py"
    original = target.read_bytes()
    ambiguous = edit_args(
        "src/orders_api/service.py",
        ("EXPORT_BATCH_SIZE = 50", "EXPORT_BATCH_SIZE = 25"),
        ("order", "ORDER"),
    )
    result = await tools.dispatch("edit", json.dumps(ambiguous))
    assert result.error and "matches" in result.content
    missing = edit_args("src/orders_api/service.py", ("EXPORT_BATCH_SIZE = 50", "x"), ("nope", "y"))
    assert "not found" in (await tools.dispatch("edit", json.dumps(missing))).content
    overlap = edit_args(
        "src/orders_api/service.py", ("EXPORT_BATCH_SIZE = 50", "a"), ("_SIZE = 50", "b")
    )
    assert "overlap" in (await tools.dispatch("edit", json.dumps(overlap))).content
    assert target.read_bytes() == original

    good = edit_args(
        "src/orders_api/service.py",
        ("EXPORT_BATCH_SIZE = 50", "EXPORT_BATCH_SIZE = 25"),
        ('CSV_COLUMNS = ("id",', 'CSV_COLUMNS = (\n    "id",'),
    )
    result = await tools.dispatch("edit", json.dumps(good))
    assert result.edited and "+EXPORT_BATCH_SIZE = 25" in result.content
    text = target.read_text()
    assert "EXPORT_BATCH_SIZE = 25" in text and 'CSV_COLUMNS = (\n    "id",' in text


async def test_create_then_edit_within_step(tmp_path: Path) -> None:
    step = QUALIFY_STEP.model_copy(
        update={
            "writes": (
                *QUALIFY_STEP.writes,
                WritePermission(
                    path="src/orders_api/filters/minimum.py", operation=WriteOperation.CREATE
                ),
            )
        }
    )
    tools, worktree, _ = await dispatcher_for(tmp_path, step)
    rel = "src/orders_api/filters/minimum.py"
    assert (
        "does not exist"
        in (await tools.dispatch("edit", json.dumps(edit_args(rel, ("a", "b"))))).content
    )
    created = await tools.dispatch(
        "edit", json.dumps({"path": rel, "operation": "create", "content": "LIMIT = 1\n"})
    )
    assert created.edited, created.content
    edited = await tools.dispatch("edit", json.dumps(edit_args(rel, ("LIMIT = 1", "LIMIT = 2"))))
    assert edited.edited
    assert (worktree / rel).read_text() == "LIMIT = 2\n"
    diff = await tools.dispatch("diff", "{}")
    assert "+LIMIT = 2" in diff.content
    assert "test_qualify" not in diff.content


async def test_invalid_arguments_are_free_tool_errors(tmp_path: Path) -> None:
    tools, _, _ = await dispatcher_for(tmp_path)
    for name, raw in [
        ("read", "{not json"),
        ("read", "[]"),
        ("read", json.dumps({"path": "src", "bogus": 1})),
        ("search", json.dumps({"query": ""})),
        ("explode", "{}"),
        ("edit", json.dumps({"path": "src/orders_api/service.py", "operation": "edit"})),
    ]:
        result = await tools.dispatch(name, raw)
        assert result.error and result.content.startswith("ERROR"), (name, raw)
    assert isinstance(tools.ctx.control, NullControl) and tools.ctx.control.verifies == 0


async def test_search_and_read_respect_exclusions(tmp_path: Path) -> None:
    tools, worktree, _ = await dispatcher_for(tmp_path)
    (worktree / ".env").write_text("API_TOKEN=fetch_page-secret\n")
    found = await tools.dispatch("search", json.dumps({"query": "fetch_page"}))
    assert "src/orders_api/repository.py:" in found.content
    assert "src/orders_api/service.py:" in found.content  # the unlisted caller
    assert "secret" not in found.content
    paged = await tools.dispatch("search", json.dumps({"query": "def ", "max_results": 2}))
    assert "offset=2" in paged.content
    by_path = await tools.dispatch("search", json.dumps({"query": "time_utils"}))
    assert "src/orders_api/time_utils.py (path match)" in by_path.content

    read = await tools.dispatch(
        "read", json.dumps({"path": "src/orders_api/service.py", "start_line": 15, "end_line": 17})
    )
    assert read.content.splitlines()[1].startswith("L15: ")
    assert "lines 15-17 of" in read.content
    for blocked in (".env", ".git/config", "src/../.env"):
        assert (await tools.dispatch("read", json.dumps({"path": blocked}))).error
    listing = await tools.dispatch("read", json.dumps({"path": "src/orders_api"}))
    assert "src/orders_api/schemas.py" in listing.content
    new_test = await tools.dispatch("read", json.dumps({"path": "tests/test_qualify_min_total.py"}))
    assert "min_total_cents" in new_test.content
    assert (
        is_excluded("deploy/id_rsa")
        and is_excluded("a/.env.local")
        and not is_excluded("src/env.py")
    )


async def test_blocked_reports_missing_paths(tmp_path: Path) -> None:
    tools, _, _ = await dispatcher_for(tmp_path)
    result = await tools.dispatch(
        "blocked",
        json.dumps(
            {
                "reason": "exporter bypasses the query",
                "missing_paths": ["src/orders_api/adapter.py"],
                "evidence": "service.py:40",
            }
        ),
    )
    assert result.terminal and result.outcome is not None
    assert result.outcome.pause_reason == PauseReason.AGENT_BLOCKED
    assert result.outcome.missing_paths == ("src/orders_api/adapter.py",)


def test_tool_specs_are_flat() -> None:
    assert [t["function"]["name"] for t in TOOL_SPECS] == [
        "search",
        "read",
        "edit",
        "diff",
        "verify",
        "blocked",
    ]
    text = json.dumps(TOOL_SPECS)
    assert "$ref" not in text and "anyOf" not in text


# ---------------------------------------------------------------- agent loop


def scripted_implementation() -> Script:
    """Discover the caller, edit three files, fail a check, resubmit, repair, pass."""
    service = MIN_TOTAL_IMPLEMENTATION["src/orders_api/service.py"]
    repository = MIN_TOTAL_IMPLEMENTATION["src/orders_api/repository.py"]
    schemas = MIN_TOTAL_IMPLEMENTATION["src/orders_api/schemas.py"]
    return [
        prose("I will look around first."),
        call("search", query="fetch_page"),
        call("read", path="src/orders_api/service.py"),
        call("edit", **edit_args("tests/test_qualify_min_total.py", ("5000", "1"))),
        call("edit", path="src/orders_api/schemas.py", operation="edit"),
        calls(
            ("edit", edit_args("src/orders_api/schemas.py", *schemas)),
            ("edit", edit_args("src/orders_api/repository.py", *repository)),
        ),
        call("edit", **edit_args("src/orders_api/service.py", *service)),
        call("verify", summary="filter before pagination"),
        call("verify", summary="same candidate again"),
        call(
            "edit",
            **edit_args(
                "src/orders_api/schemas.py",
                (
                    "        if self.page < 1:\n",
                    "        if self.min_total_cents is not None and self.min_total_cents < 0:\n"
                    '            raise ValueError("min_total_cents cannot be negative")\n'
                    "        if self.page < 1:\n",
                ),
            ),
        ),
        prose("Done: validation added."),  # prose with changes triggers verification
    ]


async def test_agent_recovers_from_failed_check_and_passes(tmp_path: Path) -> None:
    cfg, workspace, worktree, base = await make_worktree(tmp_path)
    verifier = Verifier(cfg, runner=HostRunner(), workspace=workspace)
    baseline = await verifier.run_baseline(worktree)
    await workspace.materialize_new_tests(worktree, QUALIFY_STEP)
    pre_edit = await verifier.run_pre_edit(worktree, QUALIFY_STEP)

    async def reveal(control: LocalStepControl) -> None:
        revised = QUALIFY_STEP.model_copy(
            update={"new_tests": (*QUALIFY_STEP.new_tests, RECOVERY_TEST)}
        )
        await workspace.materialize_new_tests(worktree, revised)
        control.step = revised
        control.protected_hashes = await workspace.snapshot_protected_hashes(worktree)

    control = LocalStepControl(
        verifier=verifier,
        workspace=workspace,
        worktree=worktree,
        step=QUALIFY_STEP,
        protected_hashes=await workspace.snapshot_protected_hashes(worktree),
        baseline_passed=baseline.passed_ids,
        checkpoint=base,
        before_first_gate=reveal,
    )
    client = ScriptedClient(cfg, scripted_implementation())
    outcome = await Agent(cfg, client=client, workspace=workspace).run_step(
        "run", "goal text", (), control, QUALIFY_STEP, worktree, "", pre_edit, 600
    )

    assert outcome.pause_reason is None, outcome
    assert [g.outcome for _, g in control.attempts] == ["failed", "passed"]
    assert control.failed_attempts == 1  # the identical resubmission was free
    assert len(control.usage) == 11 and not client.script
    transcript = client.requests[-1]
    tool_text = [m["content"] for m in transcript if m["role"] == "tool"]
    assert any("src/orders_api/service.py:" in t for t in tool_text)
    assert any("not in this step's write permissions" in t for t in tool_text)
    assert any(t.startswith("ERROR: edit requires") for t in tool_text)
    assert any("test_negative_minimum_is_rejected" in t for t in tool_text)
    assert any("Identical to an earlier candidate" in t for t in tool_text)
    reminders = [m["content"] for m in transcript if m["role"] == "user"][1:]
    assert reminders[0].startswith("No files have changed yet")
    brief = client.requests[0][1]["content"]
    assert QUALIFY_STEP.objective in brief and "test_min_total_filters_before_pagination" in brief
    assert "def test_pagination" in brief  # existing test body inlined
    assert RECOVERY_TEST.path not in brief and "test_negative_minimum" not in brief
    # Protected tests untouched; the passing candidate covers all three modules.
    assert "5000" in (worktree / "tests/test_qualify_min_total.py").read_text()
    _, changed = await workspace.compute_candidate_hash(
        worktree, tuple(w.path for w in QUALIFY_STEP.writes)
    )
    assert len(changed) == 3


class ScriptedControl(NullControl):
    def __init__(self, results: list[GateResult]) -> None:
        super().__init__()
        self.results = results

    async def verify(self, summary: str) -> GateResult:
        self.verifies += 1
        return self.results.pop(0)


async def test_third_failure_pause_stops_inference(tmp_path: Path) -> None:
    cfg, workspace, worktree, _ = await make_worktree(tmp_path)
    paused = GateResult(
        outcome="failed",
        stage="focused",
        summary="still failing",
        pause_reason=PauseReason.MAX_ATTEMPTS_REACHED,
    )
    control = ScriptedControl([paused])
    client = ScriptedClient(cfg, [call("verify", summary="x"), prose("never requested")])
    outcome = await Agent(cfg, client=client, workspace=workspace).run_step(
        "run", "goal", (), control, QUALIFY_STEP, worktree, "", EMPTY_REPORT, 600
    )
    assert outcome.pause_reason == PauseReason.MAX_ATTEMPTS_REACHED
    assert len(client.requests) == 1


async def test_endpoint_failure_and_budget_pause_without_charging(tmp_path: Path) -> None:
    cfg, workspace, worktree, _ = await make_worktree(tmp_path)
    control = NullControl()
    client = ScriptedClient(cfg, [InferenceError("connection refused")])
    outcome = await Agent(cfg, client=client, workspace=workspace).run_step(
        "run", "goal", (), control, QUALIFY_STEP, worktree, "", EMPTY_REPORT, 600
    )
    assert outcome.pause_reason == PauseReason.INFRA_UNAVAILABLE
    assert control.verifies == 0

    outcome = await Agent(cfg, client=ScriptedClient(cfg, []), workspace=workspace).run_step(
        "run", "goal", (), control, QUALIFY_STEP, worktree, "", EMPTY_REPORT, 0
    )
    assert outcome.pause_reason == PauseReason.TIME_BUDGET_EXCEEDED


async def test_slow_endpoint_hits_active_budget(tmp_path: Path) -> None:
    cfg, workspace, worktree, _ = await make_worktree(tmp_path)

    class Slow(ScriptedClient):
        async def complete(
            self, messages: list[Message], tools: list[dict[str, Any]] | None = None
        ) -> Completion:
            await asyncio.sleep(10)
            raise AssertionError

    outcome = await Agent(cfg, client=Slow(cfg, []), workspace=workspace).run_step(
        "run", "goal", (), NullControl(), QUALIFY_STEP, worktree, "", EMPTY_REPORT, 0.2
    )
    assert outcome.pause_reason == PauseReason.TIME_BUDGET_EXCEEDED


def test_brief_omits_stale_references_and_future_steps(tmp_path: Path) -> None:
    (tmp_path / "src/orders_api").mkdir(parents=True)
    (tmp_path / "src/orders_api/schemas.py").write_text("x = 1\n")
    step = QUALIFY_STEP.model_copy(
        update={"references": ("src/orders_api/schemas.py", "src/orders_api/gone.py")}
    )
    brief = build_brief("goal", (), step, tmp_path, "step one added OrderFilter", EMPTY_REPORT)
    assert "src/orders_api/schemas.py" in brief and "gone.py" not in brief
    assert "step one added OrderFilter" in brief


# ---------------------------------------------------------------- compaction


def test_compaction_keeps_tool_pairs_and_pins_recent_work() -> None:
    convo = Conversation("system", "brief", context_window=12_000, max_output=2_000)
    for n in range(12):
        call_id = f"c{n}"
        name = "verify" if n == 5 else "read"
        convo.messages.append(
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": call_id,
                        "type": "function",
                        "function": {"name": name, "arguments": "{}"},
                    }
                ],
            }
        )
        body = ("VERIFY FAILED " if name == "verify" else "") + "x" * 6000
        convo.messages.append({"role": "tool", "tool_call_id": call_id, "content": body})
    assert convo.estimate() > convo.limit
    assert convo.compact() > 0
    assert convo.estimate() <= convo.limit
    payload = convo.payload()
    assert payload[:2] == [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "brief"},
    ]
    ids = [c["id"] for m in payload for c in m.get("tool_calls", [])]
    results = [m["tool_call_id"] for m in payload if m["role"] == "tool"]
    assert ids == results
    assert payload[-1]["content"].endswith("x" * 100)  # most recent result intact
    verify = next(m for m in payload if m.get("tool_call_id") == "c5")
    assert verify["content"].startswith("VERIFY FAILED") and len(verify["content"]) > 6000
    assert all("_compacted" not in m for m in payload)


# ---------------------------------------------------------------- inference client


class FakeStream:
    def __init__(self, chunks: list[Any]) -> None:
        self.chunks = chunks
        self.closed = False

    def __aiter__(self) -> FakeStream:
        return self

    async def __anext__(self) -> Any:
        if not self.chunks:
            raise StopAsyncIteration
        return self.chunks.pop(0)

    async def close(self) -> None:
        self.closed = True


def chunk(
    content: str | None = None,
    tool: dict[str, Any] | None = None,
    finish: str | None = None,
    usage: tuple[int, int] | None = None,
) -> Any:
    tool_calls = None
    if tool is not None:
        tool_calls = [
            SimpleNamespace(
                index=tool["index"],
                id=tool.get("id"),
                function=SimpleNamespace(name=tool.get("name"), arguments=tool.get("args")),
            )
        ]
    choices = (
        []
        if usage
        else [
            SimpleNamespace(
                finish_reason=finish, delta=SimpleNamespace(content=content, tool_calls=tool_calls)
            )
        ]
    )
    return SimpleNamespace(
        choices=choices,
        usage=SimpleNamespace(prompt_tokens=usage[0], completion_tokens=usage[1])
        if usage
        else None,
    )


class FakeOpenAI:
    def __init__(self, outcomes: list[Any]) -> None:
        self.outcomes = outcomes
        self.kwargs: list[dict[str, Any]] = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    async def create(self, **kwargs: Any) -> Any:
        self.kwargs.append(kwargs)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def _request() -> httpx2.Request:
    return httpx2.Request("POST", "http://127.0.0.1:9/v1/chat/completions")


async def test_stream_assembles_tool_calls_and_usage(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    cfg = cfg.model_copy(
        update={
            "inference": cfg.inference.model_copy(
                update={"temperature": 0.6, "extra_body": {"top_k": 20}}
            )
        }
    )
    stream = FakeStream(
        [
            chunk(content="Looking"),
            chunk(tool={"index": 0, "id": "a", "name": "read", "args": '{"path": '}),
            chunk(tool={"index": 0, "args": '"x.py"}'}),
            chunk(tool={"index": 1, "id": "b", "name": "search", "args": '{"query": "q"}'}),
            chunk(finish="tool_calls"),
            chunk(usage=(321, 45)),
        ]
    )
    fake = FakeOpenAI([openai.APIConnectionError(request=_request()), stream])
    client = InferenceClient(cfg.inference, client=cast(openai.AsyncOpenAI, fake))
    result = await client.complete([{"role": "user", "content": "hi"}], TOOL_SPECS)
    assert result.content == "Looking"
    assert [(c.id, c.name, c.arguments) for c in result.tool_calls] == [
        ("a", "read", '{"path": "x.py"}'),
        ("b", "search", '{"query": "q"}'),
    ]
    assert (result.prompt_tokens, result.completion_tokens, result.usage_reported) == (
        321,
        45,
        True,
    )
    assert stream.closed
    sent = fake.kwargs[-1]
    assert sent["model"] == "fake-model" and sent["temperature"] == 0.6 and "top_p" not in sent
    assert sent["extra_body"] == {"top_k": 20} and sent["stream_options"] == {"include_usage": True}
    assert len(fake.kwargs) == 2  # one transient connection retry
    message = result.assistant_message()
    assert message["tool_calls"][0]["function"]["arguments"] == '{"path": "x.py"}'
    assert "reasoning_content" not in message


async def test_endpoint_errors_are_classified_not_retried(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    timeout = FakeOpenAI([openai.APITimeoutError(request=_request())])
    with pytest.raises(InferenceError, match="timed out"):
        await InferenceClient(cfg.inference, client=cast(openai.AsyncOpenAI, timeout)).complete([])
    assert not timeout.outcomes
    response = httpx2.Response(
        400, request=_request(), json={"error": {"message": "context too long"}}
    )
    bad = FakeOpenAI([openai.BadRequestError("context too long", response=response, body=None)])
    with pytest.raises(InferenceError) as info:
        await InferenceClient(cfg.inference, client=cast(openai.AsyncOpenAI, bad)).complete([])
    assert info.value.status_code == 400
    down = FakeOpenAI([openai.APIConnectionError(request=_request()) for _ in range(3)])
    with pytest.raises(InferenceError, match="unreachable"):
        await InferenceClient(cfg.inference, client=cast(openai.AsyncOpenAI, down)).complete([])


def test_api_key_is_not_part_of_request_options(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    options = InferenceClient(
        cfg.inference, client=cast(openai.AsyncOpenAI, FakeOpenAI([]))
    ).request_options()
    assert "api_key" not in json.dumps(options) and options["max_tokens"] == 4096


def test_describe_gate_does_not_duplicate_embedded_failures() -> None:
    ok = PhaseResult(outcome="passed", duration=0.0)
    bad = PhaseResult(outcome="failed", duration=0.0, longrepr="assert 1 == 2")
    focused = VerificationReport(
        exitstatus=1,
        collected=("tests/test_a.py::test_x",),
        collect_errors=(),
        outcomes={
            "tests/test_a.py::test_x": CaseResult(phases={"setup": ok, "call": bad, "teardown": ok})
        },
    )
    embedded = GateResult(
        outcome="failed",
        stage="focused",
        summary="1 mandatory case failed\n\nFAILED tests/test_a.py::test_x [call]\nassert 1 == 2",
        focused=focused,
        mandatory_ids=frozenset({"tests/test_a.py::test_x"}),
    )
    rendered = describe_gate(embedded)
    assert rendered.count("FAILED tests/test_a.py::test_x") == 1

    short = GateResult(
        outcome="failed",
        stage="focused",
        summary="1 case failed",
        focused=focused,
        mandatory_ids=frozenset({"tests/test_a.py::test_x"}),
    )
    assert "FAILED tests/test_a.py::test_x [call]" in describe_gate(short)


async def test_edit_hints_syntax_warning_and_read_limit(tmp_path: Path) -> None:
    tools, worktree, _ = await dispatcher_for(tmp_path)
    target = worktree / "src/orders_api/service.py"
    # Ambiguous edit prints matching line numbers; missing edit prints nearest line hint.
    ambiguous = edit_args("src/orders_api/service.py", ("order", "ORDER"))
    ambig_res = await tools.dispatch("edit", json.dumps(ambiguous))
    assert ambig_res.error and "lines " in ambig_res.content

    missing = edit_args(
        "src/orders_api/service.py",
        (
            "def list_orders(repository, request):\n"
            "    items = repository.fetch_page(request.offset, request.page_size)\n"
            "    WRONG_BODY = 1",
            "x",
        ),
    )
    miss_res = await tools.dispatch("edit", json.dumps(missing))
    assert miss_res.error and "Nearest line(s)" in miss_res.content and "17" in miss_res.content

    # Syntax errors keep the edit on disk and warn prominently before verify.
    bad_syntax = edit_args(
        "src/orders_api/service.py", ("EXPORT_BATCH_SIZE = 50", "EXPORT_BATCH_SIZE = (")
    )
    syn_res = await tools.dispatch("edit", json.dumps(bad_syntax))
    assert syn_res.edited and not syn_res.error
    assert "WARNING:" in syn_res.content and "syntax error" in syn_res.content
    assert "syntax_error" in syn_res.meta

    # Default read handles up to 400 lines in one call.
    long_lines = "\n".join(f"x_{i} = {i}" for i in range(350)) + "\n"
    target.write_text(long_lines)
    read_res = await tools.dispatch("read", json.dumps({"path": "src/orders_api/service.py"}))
    assert "lines 1-350 of 350" in read_res.content


async def test_length_truncation_and_failed_edit_do_not_trigger_verify(tmp_path: Path) -> None:
    cfg, workspace, worktree, _ = await make_worktree(tmp_path)
    control = NullControl()
    script: Script = [
        # Valid edit first so worktree has uncommitted changes.
        call(
            "edit",
            **edit_args(
                "src/orders_api/schemas.py", ("page_size: int = 20", "page_size: int = 21")
            ),
        ),
        # Truncated thinking turn (no tool calls, finish_reason="length") must NOT auto-verify.
        Completion("", [], "length", 100, 4096, 10, True),
        # Failed edit followed by verify in the same turn must skip verify.
        calls(
            ("edit", edit_args("src/orders_api/schemas.py", ("NONEXISTENT_LINE", "x"))),
            ("verify", {"summary": "premature verify"}),
        ),
        # Truncated tool-call JSON gives an explicit hint.
        Completion(
            "", [ToolCall("t1", "edit", '{"path": "src/orders_api/')], "length", 100, 50, 10, True
        ),
        call("blocked", reason="done testing"),
    ]
    client = ScriptedClient(cfg, script)
    outcome = await Agent(cfg, client=client, workspace=workspace).run_step(
        "run", "goal", (), control, QUALIFY_STEP, worktree, "", EMPTY_REPORT, 600
    )
    assert outcome.pause_reason == PauseReason.AGENT_BLOCKED
    assert control.verifies == 0
    # Empty length-truncated assistant message uses "" rather than None.
    length_msg = next(
        m for m in client.requests[-1] if m["role"] == "assistant" and not m.get("tool_calls")
    )
    assert length_msg["content"] == ""
    tool_msgs = [m["content"] for m in client.requests[-1] if m["role"] == "tool"]
    assert any("skipped verify" in m for m in tool_msgs)
    assert any("truncated the tool call" in m for m in tool_msgs)


def test_compaction_preserves_read_headers_and_anchor_stability() -> None:
    convo = Conversation("system", "brief", context_window=12_000, max_output=2_000)
    for n in range(10):
        call_id = f"c{n}"
        convo.messages.append(
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": call_id,
                        "type": "function",
                        "function": {"name": "read", "arguments": "{}"},
                    }
                ],
            }
        )
        convo.messages.append(
            {
                "role": "tool",
                "tool_call_id": call_id,
                "content": f"src/mod_{n}.py lines 1-200 of 300\n" + ("a = 1\n" * 900),
            }
        )
    convo.observe(Completion("", [], "tool_calls", 9_000, 50, 5, True))
    before = convo.estimate()
    assert before > convo.limit
    assert convo.compact() > 0
    assert convo._anchor_tokens is not None
    assert convo.estimate() <= convo.limit
    compacted_reads = [
        m["content"]
        for m in convo.payload()
        if m["role"] == "tool" and "omitted earlier read" in m["content"]
    ]
    assert compacted_reads and "src/mod_0.py lines 1-200 of 300" in compacted_reads[0]


async def test_stream_handles_null_usage_and_missing_tool_index(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    null_usage = SimpleNamespace(
        choices=[], usage=SimpleNamespace(prompt_tokens=None, completion_tokens=None)
    )
    no_idx_1 = SimpleNamespace(
        choices=[
            SimpleNamespace(
                finish_reason=None,
                delta=SimpleNamespace(
                    content=None,
                    tool_calls=[
                        SimpleNamespace(
                            index=None,
                            id="c1",
                            function=SimpleNamespace(name="read", arguments='{"path":'),
                        )
                    ],
                ),
            )
        ],
        usage=None,
    )
    no_idx_2 = SimpleNamespace(
        choices=[
            SimpleNamespace(
                finish_reason="tool_calls",
                delta=SimpleNamespace(
                    content=None,
                    tool_calls=[
                        SimpleNamespace(
                            index=None,
                            id=None,
                            function=SimpleNamespace(name=None, arguments=' "a.py"}'),
                        )
                    ],
                ),
            )
        ],
        usage=None,
    )
    fake = FakeOpenAI([FakeStream([no_idx_1, no_idx_2, null_usage])])
    client = InferenceClient(cfg.inference, client=cast(openai.AsyncOpenAI, fake))
    result = await client.complete([{"role": "user", "content": "hi"}], TOOL_SPECS)
    assert not result.usage_reported and result.completion_tokens > 0
    assert [(c.id, c.name, c.arguments) for c in result.tool_calls] == [
        ("c1", "read", '{"path": "a.py"}')
    ]


async def test_brief_includes_line_counts_and_resume_wip_context(tmp_path: Path) -> None:
    cfg, workspace, worktree, _ = await make_worktree(tmp_path)
    # Simulate WIP edit containing an ANSI/token sequence plus one prior failed attempt.
    service = worktree / "src/orders_api/service.py"
    original = service.read_text()
    service.write_text(original + "\n# WIP api_key=sk-abcdefghijklmnopqrstuv\n")
    prior = (
        GateResult(
            outcome="failed",
            stage="focused",
            summary="Failed candidate 1 of 3 (2 remaining). assertion failed in export",
        ),
    )
    client = ScriptedClient(cfg, [call("blocked", reason="inspected resume context")])
    outcome = await Agent(cfg, client=client, workspace=workspace).run_step(
        "run",
        "goal",
        (),
        NullControl(),
        QUALIFY_STEP,
        worktree,
        "",
        EMPTY_REPORT,
        600,
        prior_attempts=prior,
        failed_attempts=1,
    )
    assert outcome.pause_reason == PauseReason.AGENT_BLOCKED
    brief = client.requests[0][1]["content"]
    expected_lines = len(service.read_text().splitlines())
    assert f"src/orders_api/service.py (edit, {expected_lines} lines)" in brief
    assert "Failed attempts used: 1 of 3 (2 remaining)." in brief
    assert "Failed attempt 1" in brief and "assertion failed in export" in brief
    assert "Uncommitted worktree changes" in brief
    assert "src/orders_api/service.py" in brief and "sk-abc" not in brief and "[redacted]" in brief


async def test_192k_context_scales_reads_diffs_and_brief(tmp_path: Path) -> None:
    cfg, workspace, worktree, base = await make_worktree(tmp_path)
    cfg_192k = cfg.model_copy(
        update={
            "inference": cfg.inference.model_copy(
                update={"context_window": 196_608, "max_output_tokens": 32_768}
            )
        }
    )
    # 750-line file fits in a single default read call at 192K (read_default_lines=800).
    service = worktree / "src/orders_api/service.py"
    service.write_text(
        "\n".join(f"line_{i} = {i}  # padding text for diff" for i in range(750)) + "\n"
    )

    tools = ToolDispatcher(
        ToolContext(cfg_192k, workspace, worktree, QUALIFY_STEP, base, NullControl())
    )
    read_res = await tools.dispatch("read", json.dumps({"path": "src/orders_api/service.py"}))
    assert "lines 1-750 of 750" in read_res.content

    # >8KB diff is not truncated at 192K (diff_chars=48_000).
    diff_res = await tools.dispatch("diff", json.dumps({"path": "src/orders_api/service.py"}))
    assert len(diff_res.content) > 8_000 and "diff truncated" not in diff_res.content

    # >4KB new test module is inlined in brief at 192K (inline_test_chars=24_576).
    big_test = NewTestModule(
        path="tests/test_big_inline.py",
        content="def test_big():\n    x = '" + ("a" * 5_000) + "'\n    assert len(x) == 5000\n",
    )
    big_step = QUALIFY_STEP.model_copy(update={"new_tests": (big_test,)})
    brief = build_brief(
        "goal",
        (),
        big_step,
        worktree,
        "",
        EMPTY_REPORT,
        limits=context_limits(cfg_192k.inference.context_window),
    )
    assert "a" * 5_000 in brief and "read the file" not in brief

    convo = Conversation("sys", brief, context_window=196_608, max_output=32_768)
    assert convo.limit == 196_608 - 32_768 - 2048


async def test_external_paths_and_trailing_newline_feedback(tmp_path: Path) -> None:
    cfg, workspace, worktree, base = await make_worktree(tmp_path)
    assert "site-packages files are inaccessible" in SYSTEM_PROMPT
    tools = ToolDispatcher(ToolContext(cfg, workspace, worktree, QUALIFY_STEP, base, NullControl()))

    for bad in (
        "/usr/local/lib/python3.12/site-packages/pkg.py",
        "/",
        "../.venv/pkg.py",
        "src/orders_api/../../../usr/pkg.py",
    ):
        res = await tools.dispatch("read", json.dumps({"path": bad}))
        assert res.error
        assert "outside the repository worktree" in res.content
        assert "inaccessible" in res.content

    search_res = await tools.dispatch("search", json.dumps({"query": "x", "path": "/usr"}))
    assert search_res.error and "outside the repository worktree" in search_res.content

    # Missing trailing newline produces a non-fatal note; ending with \n omits it.
    no_nl = await tools.dispatch(
        "edit",
        json.dumps(
            {
                "path": "src/orders_api/service.py",
                "operation": "edit",
                "edits": [
                    {
                        "old_str": "        page_number += 1\n",
                        "new_str": "        page_number += 1",
                    }
                ],
            }
        ),
    )
    assert not no_nl.error
    assert "does not end with a trailing newline" in no_nl.content
    assert "\\ No newline at end of file" in no_nl.content
    assert (no_nl.meta["added_lines"], no_nl.meta["removed_lines"]) == (1, 1)
    read_no_nl = await tools.dispatch("read", json.dumps({"path": "src/orders_api/service.py"}))
    assert "[EOF: no trailing newline]" in read_no_nl.content

    create_step = QUALIFY_STEP.model_copy(
        update={
            "writes": (
                WritePermission(path="src/orders_api/new_mod.py", operation=WriteOperation.CREATE),
                WritePermission(path="src/orders_api/empty.py", operation=WriteOperation.CREATE),
            )
        }
    )
    create_tools = ToolDispatcher(
        ToolContext(cfg, workspace, worktree, create_step, base, NullControl())
    )
    missing_eof = await create_tools.dispatch(
        "edit",
        json.dumps(
            {
                "path": "src/orders_api/new_mod.py",
                "operation": "create",
                "content": "VALUE = 1",
            }
        ),
    )
    assert not missing_eof.error
    assert "does not end with a trailing newline" in missing_eof.content

    extra_eof = await create_tools.dispatch(
        "edit",
        json.dumps(
            {
                "path": "src/orders_api/new_mod.py",
                "operation": "edit",
                "edits": [{"old_str": "VALUE = 1", "new_str": "VALUE = 1\n\n"}],
            }
        ),
    )
    assert not extra_eof.error and "ends with trailing blank line(s)" in extra_eof.content
    assert "\\ No newline at end of file" in extra_eof.content
    read_extra = await create_tools.dispatch(
        "read", json.dumps({"path": "src/orders_api/new_mod.py"})
    )
    assert "[EOF: 1 trailing blank line(s)]" in read_extra.content

    with_eof = await create_tools.dispatch(
        "edit",
        json.dumps(
            {
                "path": "src/orders_api/new_mod.py",
                "operation": "edit",
                "edits": [{"old_str": "VALUE = 1\n\n", "new_str": "VALUE = 1\n"}],
            }
        ),
    )
    assert not with_eof.error and "trailing newline" not in with_eof.content
    read_clean = await create_tools.dispatch(
        "read", json.dumps({"path": "src/orders_api/new_mod.py"})
    )
    assert "[EOF:" not in read_clean.content

    empty_file = await create_tools.dispatch(
        "edit",
        json.dumps(
            {
                "path": "src/orders_api/empty.py",
                "operation": "create",
                "content": "",
            }
        ),
    )
    assert not empty_file.error and "trailing newline" not in empty_file.content


async def test_continuous_conversation_across_steps_pause_and_reset(tmp_path: Path) -> None:
    cfg, workspace, worktree, base = await make_worktree(tmp_path)
    cfg = cfg.model_copy(
        update={
            "inference": cfg.inference.model_copy(update={"api_key": SecretStr("super-secret-key")})
        }
    )
    convo_path = tmp_path / "state" / "conversation.json"
    step0 = Step(
        id="step-zero",
        objective="Add a helper note in time_utils",
        instructions="Keep time_utils clean.",
        writes=(
            WritePermission(path="src/orders_api/time_utils.py", operation=WriteOperation.EDIT),
        ),
        existing_tests=("tests/test_orders.py::test_pagination",),
    )
    passed = GateResult(
        outcome="passed",
        stage="complete",
        summary="all mandatory cases passed",
        focused=VerificationReport(
            exitstatus=0,
            collected=("tests/test_orders.py::test_pagination",),
            collect_errors=(),
            outcomes={
                "tests/test_orders.py::test_pagination": CaseResult(
                    phases={
                        p: PhaseResult(outcome="passed", duration=0.01)
                        for p in ("setup", "call", "teardown")
                    }
                )
            },
        ),
        mandatory_ids=frozenset({"tests/test_orders.py::test_pagination"}),
    )

    client0 = ScriptedClient(
        cfg,
        [
            call("read", path="src/orders_api/time_utils.py"),
            call(
                "edit",
                path="src/orders_api/time_utils.py",
                operation="edit",
                edits=[
                    {
                        "old_str": "def to_iso_utc(",
                        "new_str": "# step 0 helper\ndef to_iso_utc(",
                    }
                ],
            ),
            call("verify", summary="verify step 0 super-secret-key"),
        ],
    )
    outcome0 = await Agent(cfg, client=client0, workspace=workspace).run_step(
        "run-1",
        "overall goal",
        (),
        ScriptedControl([passed]),
        step0,
        worktree,
        "",
        EMPTY_REPORT,
        600,
        conversation_path=convo_path,
    )
    assert outcome0.pause_reason is None
    assert convo_path.is_file()
    raw_saved = convo_path.read_text(encoding="utf-8")
    assert "super-secret-key" not in raw_saved
    saved_payload = json.loads(raw_saved)
    assert saved_payload["last_outcome"] == "passed"
    assert saved_payload["had_wip"] is False

    # Commit step 0 to advance checkpoint before starting step 1.
    await workspace.stage_and_write_tree(worktree, ["src/orders_api/time_utils.py"])
    c1 = await workspace.commit_staged(worktree, "specrail(step-zero): done")
    assert c1 != base

    step1 = Step(
        id="step-one",
        objective="Expose summary in service",
        instructions="Build on time_utils without modifying it.",
        writes=(WritePermission(path="src/orders_api/service.py", operation=WriteOperation.EDIT),),
        existing_tests=("tests/test_orders.py::test_pagination",),
    )
    # Step 1 makes a WIP edit then pauses via blocked.
    client1 = ScriptedClient(
        cfg,
        [
            call(
                "edit",
                path="src/orders_api/service.py",
                operation="edit",
                edits=[{"old_str": "EXPORT_BATCH_SIZE = 50", "new_str": "EXPORT_BATCH_SIZE = 25"}],
            ),
            call("blocked", reason="need extra permission"),
        ],
    )
    outcome1 = await Agent(cfg, client=client1, workspace=workspace).run_step(
        "run-1",
        "overall goal",
        (),
        ScriptedControl([]),
        step1,
        worktree,
        "- step-zero at " + c1[:12] + ": Add helper",
        EMPTY_REPORT,
        600,
        conversation_path=convo_path,
    )
    assert outcome1.pause_reason == PauseReason.AGENT_BLOCKED
    # First request in step 1 retained all prior step-0 messages verbatim at index 0..n-1.
    step1_opening = client1.requests[0]
    assert len(step1_opening) > len(client0.requests[-1]) + 2
    assert step1_opening[: len(client0.requests[-1])] == client0.requests[-1]
    transition_msg = step1_opening[-1]["content"]
    assert transition_msg.startswith("# Step transition")
    assert "step-zero" in transition_msg and c1[:12] in transition_msg
    assert "# Goal\noverall goal" not in transition_msg
    assert json.loads(convo_path.read_text(encoding="utf-8"))["had_wip"] is True

    # Simulate update_plan resetting the worktree to checkpoint before resuming step 1.
    await workspace.reset_to_commit(worktree, c1)
    client1_reset = ScriptedClient(cfg, [call("blocked", reason="checked after reset")])
    outcome1_reset = await Agent(cfg, client=client1_reset, workspace=workspace).run_step(
        "run-1",
        "overall goal",
        (),
        ScriptedControl([]),
        step1,
        worktree,
        "- step-zero at " + c1[:12] + ": Add helper",
        EMPTY_REPORT,
        600,
        conversation_path=convo_path,
    )
    assert outcome1_reset.pause_reason == PauseReason.AGENT_BLOCKED
    assert "# Step resumed (worktree reset)" in client1_reset.requests[0][-1]["content"]
    assert any("EXPORT_BATCH_SIZE = 25" in json.dumps(m) for m in client1_reset.requests[0][:-1])

    # Now resume with WIP preserved on disk (no reset).
    (worktree / "src/orders_api/service.py").write_text(
        (worktree / "src/orders_api/service.py").read_text() + "\n# WIP\n"
    )
    client1_wip = ScriptedClient(
        cfg,
        [call("verify", summary="ship"), call("blocked", reason="after verify")],
    )
    await Agent(cfg, client=client1_wip, workspace=workspace).run_step(
        "run-1",
        "overall goal",
        (),
        ScriptedControl([passed]),
        step1,
        worktree,
        "- step-zero at " + c1[:12] + ": Add helper",
        EMPTY_REPORT,
        600,
        conversation_path=convo_path,
    )
    resumed_msg = client1_wip.requests[0][-1]["content"]
    assert resumed_msg.startswith("# Step resumed\n")
    assert "worktree reset" not in resumed_msg
    assert "# Uncommitted worktree changes" in resumed_msg


def test_sanitize_messages_and_compaction_pins_active_step_brief() -> None:
    broken = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "# Goal\ng"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "read", "arguments": "{}"}}
            ],
        },
        {"role": "tool", "tool_call_id": "c1", "content": "file body"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": "c2", "type": "function", "function": {"name": "edit", "arguments": "{}"}}
            ],
        },
        # Interrupted before tool reply for c2 arrived.
    ]
    cleaned = _sanitize_messages(broken)
    assert cleaned is not None and len(cleaned) == 4

    convo = Conversation("sys", "# Goal\ng", context_window=32_768, max_output=4_096)
    convo.messages.append({"role": "user", "content": "a" * 3000})
    convo.messages.append({"role": "assistant", "content": "step 0 done"})
    convo.messages.append(
        {
            "role": "user",
            "content": "# Step transition\nKeep this active brief\n\n# Objective\nX" + ("z" * 400),
        }
    )
    for idx in range(25):
        call_id = f"r_{idx}"
        convo.messages.append(
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": call_id,
                        "type": "function",
                        "function": {"name": "read", "arguments": "{}"},
                    }
                ],
            }
        )
        convo.messages.append(
            {"role": "tool", "tool_call_id": call_id, "content": f"f.py lines 1-100\n{'x' * 5000}"}
        )
    assert convo.compact() > 0
    step_briefs = [
        m["content"]
        for m in convo.messages
        if m["role"] == "user" and str(m.get("content", "")).startswith("# Step transition")
    ]
    assert len(step_briefs) == 1 and "Keep this active brief" in step_briefs[0]
