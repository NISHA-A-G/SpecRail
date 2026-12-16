"""The local agent loop (StepRunnerProtocol) and an in-memory step control.

One conversation per step. The model investigates, edits and verifies through the tools in
:mod:`specrail.tools`; the harness decides when the step ends. A prose claim never ends a
step: unverified changes are verified automatically and an empty candidate gets a reminder.
"""

from __future__ import annotations

import ast
import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from specrail.config import ProjectConfig
from specrail.events import (
    EventKind,
    EventSink,
    bind_event_sink,
    bind_step_id,
    current_event_sink,
    emit_event,
    sink_for_control,
)
from specrail.inference import Completion, InferenceClient, InferenceError, Message
from specrail.protocols import StepControlProtocol
from specrail.schemas import (
    Fact,
    GateResult,
    PauseReason,
    Step,
    StepExecutionOutcome,
    UsageEvent,
    VerificationReport,
)
from specrail.tools import (
    TOOL_SPECS,
    ToolContext,
    ToolDispatcher,
    ToolResult,
    report_failures,
)
from specrail.verifier import Verifier
from specrail.workspace import Workspace

log = logging.getLogger(__name__)

INLINE_TEST_LIMIT = 4096
RESERVED_TOKENS = 2048
CHARS_PER_TOKEN = 3
PINNED_RECENT_GROUPS = 2

SYSTEM_PROMPT = """\
You are a careful senior Python engineer implementing one step of an accepted plan inside \
a private Git worktree. You have six tools: search, read, edit, diff, verify and blocked.

How to work:
- Trace the affected behavior from a caller to its implementation. Use search and read \
to resolve uncertainties. Treat suggested approaches as hypotheses and check them against \
the code. Follow the agreed behavior and write permissions.
- You may write only the files under "Write permissions". Tests, fixtures and project \
configuration belong to the harness and cannot be changed.
- Make the smallest coherent change. Reuse existing abstractions where their assumptions \
hold. Check how your change affects existing callers, including behavior the tests omit.
- Call verify with a short summary. On failure, compare expected and observed behavior, \
trace the cause and repair it before retrying. Each distinct failed candidate costs an attempt.
- If the step cannot be completed with the given permissions or requirements, call blocked \
with the exact missing paths and evidence.
- Only a passing verify completes the step. Describing the work in prose does not.
"""


def _test_source(worktree: Path, node: str) -> str | None:
    """Source of the test function a node ID names, or None when it cannot be found."""
    path, _, rest = node.partition("::")
    names = [part.split("[", 1)[0] for part in rest.split("::") if part]
    try:
        source = (worktree / path).read_text(encoding="utf-8")
        tree: ast.AST = ast.parse(source)
    except (OSError, SyntaxError, UnicodeDecodeError):
        return None
    scope = tree
    for name in names:
        found = next(
            (
                child
                for child in ast.iter_child_nodes(scope)
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                and child.name == name
            ),
            None,
        )
        if found is None:
            return None
        scope = found
    return ast.get_source_segment(source, scope) if scope is not tree else None


def build_brief(
    goal: str,
    context: tuple[Fact, ...],
    step: Step,
    worktree: Path,
    accepted_summary: str,
    pre_edit_report: VerificationReport,
) -> str:
    """The opening user message: everything the active step needs and nothing from later."""
    out: list[str] = [f"# Goal\n{goal}"]
    if context:
        out.append(
            "# Facts\n" + "\n".join(f"- {f.statement} (source: {f.source})" for f in context)
        )
    out.append(
        f"# Accepted work so far\n{accepted_summary.strip() or 'None. This is the first step.'}"
    )
    out.append(f"# Objective\n{step.objective}\n\n# Instructions\n{step.instructions}")
    out.append(
        "# Write permissions\n"
        + "\n".join(f"- {w.path} ({w.operation.value})" for w in step.writes)
    )
    references = [ref for ref in step.references if (worktree / ref).exists()]
    if references:
        out.append("# Suggested starting points\n" + "\n".join(f"- {ref}" for ref in references))
    if step.existing_tests:
        lines = ["# Mandatory existing tests (must keep passing)"]
        budget = INLINE_TEST_LIMIT
        for node in step.existing_tests:
            lines.append(f"- {node}")
            body = _test_source(worktree, node)
            if body and len(body) <= budget:
                lines.append(f"```python\n{body}\n```")
                budget -= len(body)
        out.append("\n".join(lines))
    for module in step.new_tests:
        if len(module.content) <= INLINE_TEST_LIMIT:
            out.append(
                f"# New acceptance tests: {module.path} (must pass)\n```python\n{module.content}\n```"
            )
        else:
            out.append(f"# New acceptance tests: {module.path} (must pass; read the file)")
    evidence = report_failures(pre_edit_report, frozenset(step.existing_tests), limit=3000)
    if evidence:
        out.append(
            "# Test results before your changes\nFailures from a missing interface are expected "
            f"for new behaviour.\n{evidence}"
        )
    out.append("Start by investigating the code, then implement, then call verify.")
    return "\n\n".join(out)


# ---------------------------------------------------------------- context management


def _chars(messages: list[Message]) -> int:
    return sum(len(json.dumps(m, ensure_ascii=False)) for m in messages)


class Conversation:
    """Messages plus a token estimate anchored on the endpoint's reported usage."""

    def __init__(self, system: str, brief: str, context_window: int, max_output: int) -> None:
        self.messages: list[Message] = [
            {"role": "system", "content": system},
            {"role": "user", "content": brief},
        ]
        self.limit = context_window - max_output - RESERVED_TOKENS
        self._anchor_tokens: int | None = None
        self._anchor_len = 0

    def observe(self, completion: Completion) -> None:
        """Called after the assistant message is appended."""
        if completion.usage_reported:
            self._anchor_tokens = completion.prompt_tokens + completion.completion_tokens
            self._anchor_len = len(self.messages)
        else:
            self._anchor_tokens = None

    def estimate(self) -> int:
        if self._anchor_tokens is None:
            return _chars(self.messages) // CHARS_PER_TOKEN
        return self._anchor_tokens + _chars(self.messages[self._anchor_len :]) // CHARS_PER_TOKEN

    def compact(self) -> int:
        """Replace stale tool output until the request fits. Returns messages shortened.

        Pinned: system prompt, step brief, the latest verify result and the last few complete
        tool-call groups. Every tool_call_id keeps its tool message.
        """
        if self.estimate() <= self.limit:
            return 0
        names: dict[str, str] = {}
        group_starts: list[int] = []
        for index, message in enumerate(self.messages):
            for call in message.get("tool_calls") or ():
                names[call["id"]] = call["function"]["name"]
            if message["role"] == "assistant":
                group_starts.append(index)
        pinned_from = (
            group_starts[-PINNED_RECENT_GROUPS] if len(group_starts) >= PINNED_RECENT_GROUPS else 2
        )
        last_verify = max(
            (i for i, m in enumerate(self.messages) if _is_verify_result(m, names)), default=-1
        )
        shortened = 0
        for priority in (("read", "search", "diff"), ("edit", "verify", "user", "assistant")):
            for index in range(2, pinned_from):
                if self.estimate() <= self.limit:
                    return shortened
                message = self.messages[index]
                if index == last_verify or message.get("_compacted"):
                    continue
                kind = _kind(message, names)
                if kind not in priority:
                    continue
                content = message.get("content") or ""
                if len(content) < 200:
                    continue
                message["content"] = (
                    f"[omitted earlier {kind} output; repeat the call if still needed]"
                    if kind in {"read", "search", "diff"}
                    else content[:160] + " …[shortened]"
                )
                message["_compacted"] = True
                self._anchor_tokens = None
                shortened += 1
        return shortened

    def payload(self) -> list[Message]:
        return [{k: v for k, v in m.items() if not k.startswith("_")} for m in self.messages]


def _kind(message: Message, names: dict[str, str]) -> str:
    if message["role"] == "tool":
        return names.get(message.get("tool_call_id", ""), "tool")
    return str(message["role"])


def _is_verify_result(message: Message, names: dict[str, str]) -> bool:
    content = message.get("content") or ""
    return (
        message["role"] == "tool" and names.get(message.get("tool_call_id", "")) == "verify"
    ) or (message["role"] == "user" and "VERIFY " in content[:200])


# ---------------------------------------------------------------- the agent


class Agent:
    """StepRunnerProtocol backed by the configured OpenAI-compatible endpoint."""

    def __init__(
        self,
        config: ProjectConfig,
        *,
        client: InferenceClient | None = None,
        workspace: Workspace | None = None,
    ) -> None:
        self.config = config
        self.client = client or InferenceClient(config.inference)
        self.workspace = workspace or Workspace(config)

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
    ) -> StepExecutionOutcome:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + remaining_budget_s
        checkpoint = await self.workspace.head(worktree)
        dispatcher = ToolDispatcher(
            ToolContext(
                config=self.config,
                workspace=self.workspace,
                worktree=worktree,
                step=step,
                checkpoint=checkpoint,
                control=control,
            )
        )
        brief = build_brief(goal, context, step, worktree, accepted_summary, pre_edit_report)
        convo = Conversation(
            SYSTEM_PROMPT,
            brief,
            self.config.inference.context_window,
            self.config.inference.max_output_tokens,
        )
        idle_limit = self.config.budgets.max_tool_turns_without_edit
        idle_turns = 0
        turn = 0
        log.info("step started", extra={"run_id": run_id, "step_id": step.id})
        sink = sink_for_control(control)

        with bind_event_sink(sink), bind_step_id(step.id):
            emit_event(
                EventKind.STEP_STARTED,
                objective=step.objective,
                writes=[w.path for w in step.writes],
                existing_tests=list(step.existing_tests),
                new_tests=[t.path for t in step.new_tests],
                budget_s=round(remaining_budget_s, 1),
            )
            while True:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    return await self._out_of_time(step, worktree, checkpoint, "active-time budget")
                turn += 1
                if (shortened := convo.compact()) > 0:
                    emit_event(
                        EventKind.CONTEXT_COMPACTED,
                        turn=turn,
                        shortened=shortened,
                        estimated_tokens=convo.estimate(),
                    )
                emit_event(
                    EventKind.LLM_WAITING,
                    turn=turn,
                    estimated_tokens=convo.estimate(),
                    context_limit=convo.limit,
                )
                try:
                    async with asyncio.timeout(remaining):
                        completion = await self.client.complete(convo.payload(), TOOL_SPECS)
                except TimeoutError:
                    return await self._out_of_time(step, worktree, checkpoint, "active-time budget")
                except InferenceError as exc:
                    return StepExecutionOutcome(
                        summary="Inference endpoint failure",
                        pause_reason=PauseReason.INFRA_UNAVAILABLE,
                        evidence=str(exc),
                    )
                emit_event(
                    EventKind.LLM_RESPONDED,
                    turn=turn,
                    duration_ms=completion.duration_ms,
                    prompt_tokens=completion.prompt_tokens,
                    completion_tokens=completion.completion_tokens,
                    tool_calls=len(completion.tool_calls),
                    prose_chars=len(completion.content),
                )
                await control.record_usage(
                    UsageEvent(
                        model_id=self.client.model_id,
                        prompt_tokens=completion.prompt_tokens,
                        completion_tokens=completion.completion_tokens,
                        tool_calls=len(completion.tool_calls),
                        duration_ms=completion.duration_ms,
                    )
                )
                convo.messages.append(completion.assistant_message())
                convo.observe(completion)

                if completion.tool_calls:
                    edited = False
                    for call in completion.tool_calls:
                        result = await dispatcher.dispatch(
                            call.name, call.arguments, turn=turn, call_id=call.id
                        )
                        convo.messages.append(
                            {"role": "tool", "tool_call_id": call.id, "content": result.content}
                        )
                        edited = edited or result.edited
                        if result.terminal:
                            return _finish(result)
                    idle_turns = 0 if edited else idle_turns + 1
                else:
                    result = await self._prose_turn(
                        dispatcher, step, worktree, completion, turn=turn
                    )
                    convo.messages.append({"role": "user", "content": result.content})
                    if result.terminal:
                        return _finish(result)
                    idle_turns += 1

                if idle_turns >= 2 * idle_limit:
                    return StepExecutionOutcome(
                        summary=f"No edits in {idle_turns} consecutive turns",
                        pause_reason=PauseReason.TIME_BUDGET_EXCEEDED,
                        evidence=await self._diff_evidence(step, worktree, checkpoint),
                    )
                if idle_turns == idle_limit:
                    emit_event(
                        EventKind.AGENT_NOTICE,
                        notice="idle_warning",
                        turn=turn,
                        idle_turns=idle_turns,
                        idle_limit=idle_limit,
                    )
                    convo.messages.append(
                        {
                            "role": "user",
                            "content": f"You have used {idle_turns} turns without editing. Decide "
                            "now: edit the authorized files, verify, or call blocked with evidence.",
                        }
                    )

    async def _prose_turn(
        self,
        dispatcher: ToolDispatcher,
        step: Step,
        worktree: Path,
        completion: Completion,
        *,
        turn: int | None = None,
    ) -> ToolResult:
        _, changed = await self.workspace.compute_candidate_hash(
            worktree, tuple(w.path for w in step.writes)
        )
        if not changed:
            emit_event(EventKind.AGENT_NOTICE, notice="prose_no_changes", turn=turn)
            return ToolResult(
                "No files have changed yet and only a passing verify completes the step. "
                f"Objective: {step.objective}\nUse the tools to investigate and edit."
            )
        emit_event(EventKind.AGENT_NOTICE, notice="prose_auto_verify", turn=turn)
        summary = (completion.content or "Changes completed")[:2000]
        result = await dispatcher.dispatch(
            "verify",
            json.dumps({"summary": summary}),
            turn=turn,
            call_id=f"auto_{turn}" if turn is not None else None,
        )
        result.content = (
            "You replied without a tool call, so the harness verified your current changes.\n"
            + result.content
        )
        return result

    async def _diff_evidence(self, step: Step, worktree: Path, checkpoint: str) -> str:
        diff = await self.workspace.get_diff(
            worktree, checkpoint, paths=tuple(w.path for w in step.writes)
        )
        return diff[:8000]

    async def _out_of_time(
        self, step: Step, worktree: Path, checkpoint: str, what: str
    ) -> StepExecutionOutcome:
        return StepExecutionOutcome(
            summary=f"Step {step.id} exhausted its {what}; work is preserved",
            pause_reason=PauseReason.TIME_BUDGET_EXCEEDED,
            evidence=await self._diff_evidence(step, worktree, checkpoint),
        )


def _finish(result: ToolResult) -> StepExecutionOutcome:
    if result.outcome is not None:
        return result.outcome
    gate = result.gate
    assert gate is not None
    if gate.outcome == "passed":
        return StepExecutionOutcome(summary=gate.summary)
    return StepExecutionOutcome(
        summary=f"Verification paused the step ({gate.stage})",
        pause_reason=gate.pause_reason,
        evidence=gate.summary[:8000],
    )


# ---------------------------------------------------------------- in-memory control


class LocalStepControl:
    """StepControlProtocol without persistence, for qualification and evaluation.

    Mirrors the coordinator's rules: candidates are hashed and deduplicated per assignment,
    empty candidates are rejected free of charge, and the last allowed failure pauses.
    """

    def __init__(
        self,
        *,
        verifier: Verifier,
        workspace: Workspace,
        worktree: Path,
        step: Step,
        protected_hashes: dict[str, str],
        baseline_passed: frozenset[str],
        checkpoint: str,
        max_failed_attempts: int = 3,
        before_first_gate: Callable[[LocalStepControl], Awaitable[None]] | None = None,
        event_sink: EventSink | None = None,
    ) -> None:
        self.verifier = verifier
        self.workspace = workspace
        self.worktree = worktree
        self.step = step
        self.protected_hashes = protected_hashes
        self.baseline_passed = baseline_passed
        self.checkpoint = checkpoint
        self.max_failed_attempts = max_failed_attempts
        self.before_first_gate = before_first_gate
        self.event_sink: EventSink = event_sink or current_event_sink()
        self.failed_attempts = 0
        self.attempts: list[tuple[str, GateResult]] = []
        self.usage: list[UsageEvent] = []
        self.verify_calls = 0
        self._cache: dict[tuple[str, str], GateResult] = {}
        self.started = time.monotonic()

    async def record_usage(self, event: UsageEvent) -> None:
        self.usage.append(event)

    async def verify(self, summary: str) -> GateResult:
        self.verify_calls += 1
        if self.before_first_gate is not None:
            hook, self.before_first_gate = self.before_first_gate, None
            await hook(self)
        digest, changed = await self.workspace.compute_candidate_hash(
            self.worktree, tuple(w.path for w in self.step.writes)
        )
        if not changed:
            result = GateResult(
                outcome="no_change", stage="scope", summary="No source changes to verify"
            )
            self.event_sink.emit(
                EventKind.VERIFY_FINISHED,
                step_id=self.step.id,
                outcome=result.outcome,
                stage=result.stage,
                cached=False,
                changed_paths=[],
                summary=result.summary,
            )
            return result
        key = (self.step.assignment_hash(), digest)
        cached = self._cache.get(key)
        if cached is not None:
            self.event_sink.emit(
                EventKind.VERIFY_FINISHED,
                step_id=self.step.id,
                outcome=cached.outcome,
                stage=cached.stage,
                cached=True,
                changed_paths=changed,
                summary=cached.summary,
            )
            return cached.model_copy(
                update={
                    "summary": "Identical to an earlier candidate; no attempt used.\n"
                    + cached.summary
                }
            )
        result = await self.verifier.run_gate(
            self.worktree,
            self.step,
            self.protected_hashes,
            self.baseline_passed,
            frozenset(),
            self.checkpoint,
        )
        if result.outcome == "failed":
            self.failed_attempts += 1
            if self.failed_attempts >= self.max_failed_attempts:
                result = result.model_copy(
                    update={"pause_reason": PauseReason.MAX_ATTEMPTS_REACHED}
                )
        if result.outcome in {"passed", "failed"}:
            self._cache[key] = result
        self.attempts.append((digest, result))
        self.event_sink.emit(
            EventKind.VERIFY_FINISHED,
            step_id=self.step.id,
            outcome=result.outcome,
            stage=result.stage,
            cached=False,
            failed_attempts=self.failed_attempts,
            max_attempts=self.max_failed_attempts,
            changed_paths=changed,
            summary=result.summary,
        )
        return result

    def totals(self) -> dict[str, Any]:
        return {
            "turns": len(self.usage),
            "prompt_tokens": sum(e.prompt_tokens for e in self.usage),
            "completion_tokens": sum(e.completion_tokens for e in self.usage),
            "tool_calls": sum(e.tool_calls for e in self.usage),
            "inference_ms": sum(e.duration_ms for e in self.usage),
            "verify_calls": self.verify_calls,
            "failed_attempts": self.failed_attempts,
        }
