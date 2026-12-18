"""The local agent loop (StepRunnerProtocol) and an in-memory step control.

One continuous conversation per run (persisted across steps and pauses when a conversation
path is provided, or isolated to one step otherwise). The model investigates, edits and verifies
through the tools in :mod:`specrail.tools`; the harness decides when the step ends. A prose claim
never ends a step: unverified changes are verified automatically and an empty candidate gets a
reminder.
"""

from __future__ import annotations

import ast
import asyncio
import hashlib
import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from specrail.config import ContextLimits, ProjectConfig, context_limits
from specrail.events import (
    EventKind,
    EventSink,
    bind_event_sink,
    bind_step_id,
    current_event_sink,
    emit_event,
    redact,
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
    WriteOperation,
)
from specrail.storage import private_dir
from specrail.tools import (
    TOOL_SPECS,
    ToolContext,
    ToolDispatcher,
    ToolResult,
    describe_gate,
    report_failures,
)
from specrail.verifier import Verifier
from specrail.workspace import Workspace, atomic_write_bytes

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
(repo-relative paths only; external or installed site-packages files are inaccessible) to resolve \
uncertainties. Treat suggested approaches as hypotheses and check them against the code. \
Follow the agreed behavior and write permissions.
- You may write only the files under "Write permissions". Tests, fixtures and project \
configuration belong to the harness and cannot be changed.
- Make the smallest coherent change. Reuse existing abstractions where their assumptions \
hold. Check how your change affects existing callers, including behavior the tests omit.
- If an edit fails to match, re-read the surrounding lines instead of guessing. Check diff \
and ensure all Python edits are complete and syntactically valid before calling verify.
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


def _clip_brief(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + "\n…[truncated]"


def _goal_digest(goal: str) -> str:
    return hashlib.sha256(goal.encode("utf-8")).hexdigest()


def _facts_digest(context: tuple[Fact, ...]) -> str:
    payload = json.dumps([f.model_dump(mode="json") for f in context], sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _append_step_sections(
    out: list[str],
    *,
    step: Step,
    worktree: Path,
    pre_edit_report: VerificationReport,
    lim: ContextLimits,
    max_failed_attempts: int | None,
    prior_attempts: tuple[GateResult, ...],
    failed_attempts: int,
    wip_paths: tuple[str, ...],
    wip_diff: str,
) -> None:
    out.append(f"# Objective\n{step.objective}\n\n# Instructions\n{step.instructions}")
    write_lines: list[str] = []
    for w in step.writes:
        detail = w.operation.value
        if w.operation == WriteOperation.EDIT:
            target = worktree / w.path
            try:
                if target.is_file():
                    line_count = len(
                        target.read_text(encoding="utf-8", errors="replace").splitlines()
                    )
                    detail = f"{detail}, {line_count} lines"
            except OSError:
                pass
        write_lines.append(f"- {w.path} ({detail})")
    out.append("# Write permissions\n" + "\n".join(write_lines))
    references = [ref for ref in step.references if (worktree / ref).exists()]
    if references:
        out.append("# Suggested starting points\n" + "\n".join(f"- {ref}" for ref in references))
    if step.existing_tests:
        lines = ["# Mandatory existing tests (must keep passing)"]
        budget = lim.inline_test_chars
        for node in step.existing_tests:
            lines.append(f"- {node}")
            body = _test_source(worktree, node)
            if body and len(body) <= budget:
                lines.append(f"```python\n{body}\n```")
                budget -= len(body)
        out.append("\n".join(lines))
    for module in step.new_tests:
        if len(module.content) <= lim.inline_test_chars:
            out.append(
                f"# New acceptance tests: {module.path} (must pass)\n```python\n{module.content}\n```"
            )
        else:
            out.append(f"# New acceptance tests: {module.path} (must pass; read the file)")
    evidence = report_failures(
        pre_edit_report,
        frozenset(step.existing_tests),
        limit=lim.pre_edit_failure_chars,
        case_limit=lim.failure_case_chars,
    )
    if evidence:
        out.append(
            "# Test results before your changes\nFailures from a missing interface are expected "
            f"for new behaviour.\n{evidence}"
        )
    if prior_attempts or failed_attempts:
        attempt_lines = ["# Earlier attempts on this step"]
        if max_failed_attempts is not None:
            remaining = max(0, max_failed_attempts - failed_attempts)
            attempt_lines.append(
                f"Failed attempts used: {failed_attempts} of {max_failed_attempts} "
                f"({remaining} remaining)."
            )
        else:
            attempt_lines.append(f"Failed attempts used: {failed_attempts}.")
        labeled: list[str] = []
        failed_num = 0
        for attempt in prior_attempts:
            if attempt.outcome == "failed":
                failed_num += 1
                label = f"Failed attempt {failed_num}"
            else:
                label = f"Prior {attempt.outcome} (did not count against budget)"
            rendered = describe_gate(
                attempt,
                failure_limit=lim.failure_report_chars,
                case_limit=lim.failure_case_chars,
            )
            labeled.append(f"- {label}:\n{_clip_brief(rendered, lim.prior_attempt_chars)}")
        attempt_lines.extend(labeled[-5:])
        out.append("\n".join(attempt_lines))
    elif max_failed_attempts is not None:
        out.append(
            f"Attempt budget: up to {max_failed_attempts} distinct failed verify candidate(s) "
            "before the step pauses."
        )
    if wip_paths or wip_diff.strip():
        wip_lines = ["# Uncommitted worktree changes (preserved from before resume)"]
        if wip_paths:
            wip_lines.append("Changed files: " + ", ".join(wip_paths))
        if wip_diff.strip():
            clipped = _clip_brief(wip_diff.strip(), lim.wip_diff_chars)
            wip_lines.append(f"```diff\n{clipped}\n```")
        wip_lines.append("Inspect and build on or fix these changes before calling verify.")
        out.append("\n".join(wip_lines))
    out.append("Start by investigating the code, then implement, then call verify.")


def build_brief(
    goal: str,
    context: tuple[Fact, ...],
    step: Step,
    worktree: Path,
    accepted_summary: str,
    pre_edit_report: VerificationReport,
    *,
    max_failed_attempts: int | None = None,
    prior_attempts: tuple[GateResult, ...] = (),
    failed_attempts: int = 0,
    wip_paths: tuple[str, ...] = (),
    wip_diff: str = "",
    limits: ContextLimits | None = None,
) -> str:
    """The opening user message: everything the active step needs and nothing from later."""
    lim = limits or context_limits(32_768)
    out: list[str] = [f"# Goal\n{goal}"]
    if context:
        out.append(
            "# Facts\n" + "\n".join(f"- {f.statement} (source: {f.source})" for f in context)
        )
    out.append(
        f"# Accepted work so far\n{accepted_summary.strip() or 'None. This is the first step.'}"
    )
    _append_step_sections(
        out,
        step=step,
        worktree=worktree,
        pre_edit_report=pre_edit_report,
        lim=lim,
        max_failed_attempts=max_failed_attempts,
        prior_attempts=prior_attempts,
        failed_attempts=failed_attempts,
        wip_paths=wip_paths,
        wip_diff=wip_diff,
    )
    return "\n\n".join(out)


def build_continuation_brief(
    context: tuple[Fact, ...],
    step: Step,
    worktree: Path,
    accepted_summary: str,
    pre_edit_report: VerificationReport,
    *,
    checkpoint: str,
    saved: _SavedConversation,
    max_failed_attempts: int | None = None,
    prior_attempts: tuple[GateResult, ...] = (),
    failed_attempts: int = 0,
    wip_paths: tuple[str, ...] = (),
    wip_diff: str = "",
    limits: ContextLimits | None = None,
) -> str:
    """Concise delta user message appended when continuing a run conversation across steps/pauses."""
    lim = limits or context_limits(32_768)
    out: list[str] = []
    if saved.last_outcome == "passed" and checkpoint != saved.last_checkpoint:
        out.append(
            f"# Step transition\nStep `{saved.last_step_id}` passed and was committed; the current "
            f"checkpoint is `{checkpoint[:12]}`. Continue with step `{step.id}` in the same worktree."
        )
        if accepted_summary.strip():
            out.append(f"# Accepted work so far\n{accepted_summary.strip()}")
    else:
        if saved.had_wip and not wip_paths:
            out.append(
                f"# Step resumed (worktree reset)\nThe worktree was reset to checkpoint "
                f"`{checkpoint[:12]}` (uncommitted edits from before the pause were reverted). "
                f"Implement step `{step.id}` cleanly."
            )
        else:
            out.append(
                f"# Step resumed\nContinuing step `{step.id}` at checkpoint `{checkpoint[:12]}`."
            )
    if _facts_digest(context) != saved.facts_digest and context:
        out.append(
            "# Updated facts\n"
            + "\n".join(f"- {f.statement} (source: {f.source})" for f in context)
        )
    _append_step_sections(
        out,
        step=step,
        worktree=worktree,
        pre_edit_report=pre_edit_report,
        lim=lim,
        max_failed_attempts=max_failed_attempts,
        prior_attempts=prior_attempts,
        failed_attempts=failed_attempts,
        wip_paths=wip_paths,
        wip_diff=wip_diff,
    )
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
        self._limits = context_limits(context_window)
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
        pinned_count = self._limits.pinned_recent_groups
        pinned_from = group_starts[-pinned_count] if len(group_starts) >= pinned_count else 2
        last_verify = max(
            (i for i, m in enumerate(self.messages) if _is_verify_result(m, names)), default=-1
        )
        last_step_brief = max(
            (i for i, m in enumerate(self.messages) if _is_step_brief(m)), default=1
        )
        shortened = 0

        def _shrink(idx: int, msg: Message, replacement: str) -> None:
            nonlocal shortened
            old_len = len(msg.get("content") or "")
            if len(replacement) >= old_len:
                return
            msg["content"] = replacement
            msg["_compacted"] = True
            if self._anchor_tokens is not None and idx < self._anchor_len:
                saved = (old_len - len(replacement)) // CHARS_PER_TOKEN
                self._anchor_tokens = max(0, self._anchor_tokens - saved)
            shortened += 1

        for priority in (("read", "search", "diff"), ("edit", "verify", "user", "assistant")):
            for index in range(2, pinned_from):
                if self.estimate() <= self.limit:
                    return shortened
                message = self.messages[index]
                if index in {last_verify, last_step_brief} or message.get("_compacted"):
                    continue
                kind = _kind(message, names)
                if kind not in priority:
                    continue
                content = message.get("content") or ""
                if len(content) < 200:
                    continue
                if kind in {"read", "search", "diff"}:
                    header = content.splitlines()[0].strip()[:120] if kind == "read" else ""
                    replacement = (
                        f"[omitted earlier read output ({header}); repeat the call if still needed]"
                        if header
                        else f"[omitted earlier {kind} output; repeat the call if still needed]"
                    )
                else:
                    replacement = content[:160] + " …[shortened]"
                _shrink(index, message, replacement)
        if self.estimate() > self.limit and last_verify >= 2 and last_verify < pinned_from:
            last_msg = self.messages[last_verify]
            last_content = last_msg.get("content") or ""
            verify_limit = self._limits.verify_compact_chars
            if len(last_content) > verify_limit:
                _shrink(
                    last_verify,
                    last_msg,
                    last_content[: verify_limit - 500] + "\n…[shortened to fit context]",
                )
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


def _is_step_brief(message: Message) -> bool:
    if message["role"] != "user":
        return False
    content = message.get("content") or ""
    return content.startswith(("# Goal\n", "# Step transition\n", "# Step resumed"))


def _sanitize_messages(raw: object) -> list[Message] | None:
    """Validate persisted OpenAI chat messages and drop incomplete trailing tool turns."""
    if not isinstance(raw, list) or len(raw) < 2:
        return None
    if not isinstance(raw[0], dict) or raw[0].get("role") != "system":
        return None
    if not isinstance(raw[1], dict) or raw[1].get("role") != "user":
        return None

    clean: list[Message] = []
    idx = 0
    while idx < len(raw):
        msg = raw[idx]
        if not isinstance(msg, dict) or msg.get("role") not in {
            "system",
            "user",
            "assistant",
            "tool",
        }:
            return None if idx < 2 else clean
        role = msg["role"]
        if role == "tool":
            # Orphan tool message outside a resolved assistant tool_calls group.
            return clean
        if role == "assistant" and msg.get("tool_calls"):
            calls = msg["tool_calls"]
            if not isinstance(calls, list) or any(
                not isinstance(c, dict) or not isinstance(c.get("id"), str) for c in calls
            ):
                return clean
            expected = [c["id"] for c in calls]
            end = idx + 1 + len(expected)
            if end > len(raw):
                return clean
            group: list[Message] = [dict(msg)]
            seen_ids: set[str] = set()
            for j in range(idx + 1, end):
                reply = raw[j]
                if not isinstance(reply, dict) or reply.get("role") != "tool":
                    return clean
                call_id = reply.get("tool_call_id")
                if not isinstance(call_id, str) or call_id not in expected or call_id in seen_ids:
                    return clean
                seen_ids.add(call_id)
                group.append(dict(reply))
            clean.extend(group)
            idx = end
            continue
        clean.append(dict(msg))
        idx += 1
    return clean if len(clean) >= 2 else None


def _redact_secret(value: Any, secret: str) -> Any:
    if not secret or secret == "EMPTY":
        return value
    if isinstance(value, str):
        return value.replace(secret, "[redacted]")
    if isinstance(value, list):
        return [_redact_secret(item, secret) for item in value]
    if isinstance(value, dict):
        return {k: _redact_secret(v, secret) for k, v in value.items()}
    return value


@dataclass(frozen=True, slots=True)
class _SavedConversation:
    goal_digest: str
    facts_digest: str
    last_step_id: str
    last_checkpoint: str
    last_outcome: str
    had_wip: bool
    anchor_tokens: int | None
    anchor_len: int
    messages: list[Message]


def _load_conversation(path: Path, *, run_id: str, goal_digest: str) -> _SavedConversation | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None
    if (
        not isinstance(data, dict)
        or data.get("schema_version") != 1
        or data.get("run_id") != run_id
        or data.get("goal_digest") != goal_digest
    ):
        return None
    messages = _sanitize_messages(data.get("messages"))
    if messages is None:
        return None
    anchor_tokens = data.get("anchor_tokens")
    anchor_len = data.get("anchor_len")
    if (
        not isinstance(anchor_tokens, int)
        or isinstance(anchor_tokens, bool)
        or not isinstance(anchor_len, int)
        or isinstance(anchor_len, bool)
        or anchor_len < 0
        or anchor_len > len(messages)
    ):
        anchor_tokens = None
        anchor_len = 0
    return _SavedConversation(
        goal_digest=goal_digest,
        facts_digest=str(data.get("facts_digest") or ""),
        last_step_id=str(data.get("last_step_id") or ""),
        last_checkpoint=str(data.get("last_checkpoint") or ""),
        last_outcome=str(data.get("last_outcome") or "paused"),
        had_wip=bool(data.get("had_wip")),
        anchor_tokens=anchor_tokens,
        anchor_len=anchor_len,
        messages=messages,
    )


def _save_conversation(
    path: Path,
    convo: Conversation,
    *,
    run_id: str,
    goal_digest: str,
    facts_digest: str,
    step_id: str,
    checkpoint: str,
    last_outcome: str,
    had_wip: bool,
    api_key: str,
) -> None:
    sanitized = _sanitize_messages(convo.messages)
    if sanitized is None:
        return
    anchor_tokens = convo._anchor_tokens
    anchor_len = convo._anchor_len
    if anchor_len > len(sanitized):
        anchor_tokens = None
        anchor_len = 0
    payload = {
        "schema_version": 1,
        "run_id": run_id,
        "goal_digest": goal_digest,
        "facts_digest": facts_digest,
        "last_step_id": step_id,
        "last_checkpoint": checkpoint,
        "last_outcome": last_outcome,
        "had_wip": had_wip,
        "anchor_tokens": anchor_tokens,
        "anchor_len": anchor_len,
        "messages": _redact_secret(sanitized, api_key),
    }
    private_dir(path.parent)
    atomic_write_bytes(path, json.dumps(payload, ensure_ascii=False).encode("utf-8"))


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
        *,
        prior_attempts: tuple[GateResult, ...] = (),
        failed_attempts: int = 0,
        conversation_path: Path | None = None,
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
        write_paths = tuple(w.path for w in step.writes)
        _, wip_changed = await self.workspace.compute_candidate_hash(worktree, write_paths)
        wip_diff = ""
        if wip_changed:
            wip_diff = redact(
                await self.workspace.get_diff(worktree, checkpoint, paths=write_paths)
            )
        limits = context_limits(self.config.inference.context_window)
        goal_digest = _goal_digest(goal)
        facts_digest = _facts_digest(context)
        convo = self._open_conversation(
            conversation_path,
            run_id=run_id,
            goal=goal,
            goal_digest=goal_digest,
            context=context,
            step=step,
            worktree=worktree,
            accepted_summary=accepted_summary,
            pre_edit_report=pre_edit_report,
            checkpoint=checkpoint,
            prior_attempts=prior_attempts,
            failed_attempts=failed_attempts,
            wip_paths=tuple(wip_changed),
            wip_diff=wip_diff,
            limits=limits,
        )
        idle_limit = self.config.budgets.max_tool_turns_without_edit
        idle_turns = 0
        turn = 0
        ever_edited = False
        terminal_passed = False
        log.info("step started", extra={"run_id": run_id, "step_id": step.id})
        sink = sink_for_control(control)

        try:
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
                        return await self._out_of_time(
                            step, worktree, checkpoint, "active-time budget"
                        )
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
                        return await self._out_of_time(
                            step, worktree, checkpoint, "active-time budget"
                        )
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
                        block_verify = False
                        for call in completion.tool_calls:
                            if call.name == "verify" and block_verify:
                                emit_event(
                                    EventKind.AGENT_NOTICE,
                                    notice="verify_skipped",
                                    turn=turn,
                                    call_id=call.id,
                                )
                                emit_event(
                                    EventKind.TOOL_STARTED,
                                    turn=turn,
                                    call_id=call.id,
                                    tool="verify",
                                    summary="<skipped after failed edit>",
                                )
                                skip_msg = (
                                    "ERROR: skipped verify because an edit earlier in this turn failed "
                                    "or has a Python syntax error. Fix the edit before calling verify."
                                )
                                emit_event(
                                    EventKind.TOOL_FINISHED,
                                    turn=turn,
                                    call_id=call.id,
                                    tool="verify",
                                    duration_ms=0,
                                    ok=False,
                                    edited=False,
                                    error=skip_msg[:300],
                                )
                                convo.messages.append(
                                    {"role": "tool", "tool_call_id": call.id, "content": skip_msg}
                                )
                                continue
                            result = await dispatcher.dispatch(
                                call.name, call.arguments, turn=turn, call_id=call.id
                            )
                            content = result.content
                            if (
                                result.error
                                and completion.finish_reason == "length"
                                and "invalid arguments" in content
                            ):
                                content += (
                                    " (Your response hit max_tokens and truncated the tool call; "
                                    "make a smaller edit or split it.)"
                                )
                            convo.messages.append(
                                {"role": "tool", "tool_call_id": call.id, "content": content}
                            )
                            edited = edited or result.edited
                            if result.edited:
                                ever_edited = True
                            if call.name == "edit" and (
                                result.error or result.meta.get("syntax_error")
                            ):
                                block_verify = True
                            if result.terminal:
                                outcome = _finish(result)
                                terminal_passed = outcome.pause_reason is None
                                return outcome
                        idle_turns = 0 if edited else idle_turns + 1
                    elif completion.finish_reason == "length":
                        emit_event(EventKind.AGENT_NOTICE, notice="output_truncated", turn=turn)
                        convo.messages.append(
                            {
                                "role": "user",
                                "content": (
                                    "Your response hit the output token limit before emitting a tool "
                                    "call. Keep reasoning brief and call one tool now: search, read, "
                                    "edit, diff, verify, or blocked."
                                ),
                            }
                        )
                        idle_turns += 1
                    else:
                        result = await self._prose_turn(
                            dispatcher, step, worktree, completion, turn=turn
                        )
                        convo.messages.append({"role": "user", "content": result.content})
                        if result.terminal:
                            outcome = _finish(result)
                            terminal_passed = outcome.pause_reason is None
                            return outcome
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
        finally:
            if conversation_path is not None:
                _save_conversation(
                    conversation_path,
                    convo,
                    run_id=run_id,
                    goal_digest=goal_digest,
                    facts_digest=facts_digest,
                    step_id=step.id,
                    checkpoint=checkpoint,
                    last_outcome="passed" if terminal_passed else "paused",
                    had_wip=False if terminal_passed else (bool(wip_changed) or ever_edited),
                    api_key=self.config.inference.api_key.get_secret_value(),
                )

    def _open_conversation(
        self,
        conversation_path: Path | None,
        *,
        run_id: str,
        goal: str,
        goal_digest: str,
        context: tuple[Fact, ...],
        step: Step,
        worktree: Path,
        accepted_summary: str,
        pre_edit_report: VerificationReport,
        checkpoint: str,
        prior_attempts: tuple[GateResult, ...],
        failed_attempts: int,
        wip_paths: tuple[str, ...],
        wip_diff: str,
        limits: ContextLimits,
    ) -> Conversation:
        saved = (
            _load_conversation(conversation_path, run_id=run_id, goal_digest=goal_digest)
            if conversation_path is not None
            else None
        )
        if saved is not None:
            messages = list(saved.messages)
            anchor_tokens = saved.anchor_tokens
            anchor_len = saved.anchor_len
            if (
                len(messages) > 2
                and messages[-1]["role"] == "user"
                and _is_step_brief(messages[-1])
                and saved.last_step_id == step.id
                and saved.last_outcome != "passed"
            ):
                messages.pop()
                if anchor_len > len(messages):
                    anchor_tokens = None
                    anchor_len = 0
            if len(messages) >= 2 and not (
                len(messages) == 2
                and saved.last_step_id == step.id
                and saved.last_outcome != "passed"
            ):
                continuation = build_continuation_brief(
                    context,
                    step,
                    worktree,
                    accepted_summary,
                    pre_edit_report,
                    checkpoint=checkpoint,
                    saved=saved,
                    max_failed_attempts=self.config.budgets.max_failed_attempts,
                    prior_attempts=prior_attempts,
                    failed_attempts=failed_attempts,
                    wip_paths=wip_paths,
                    wip_diff=wip_diff,
                    limits=limits,
                )
                messages.append({"role": "user", "content": continuation})
                convo = Conversation(
                    SYSTEM_PROMPT,
                    "",
                    self.config.inference.context_window,
                    self.config.inference.max_output_tokens,
                )
                convo.messages = messages
                convo._anchor_tokens = anchor_tokens
                convo._anchor_len = anchor_len
                return convo

        brief = build_brief(
            goal,
            context,
            step,
            worktree,
            accepted_summary,
            pre_edit_report,
            max_failed_attempts=self.config.budgets.max_failed_attempts,
            prior_attempts=prior_attempts,
            failed_attempts=failed_attempts,
            wip_paths=wip_paths,
            wip_diff=wip_diff,
            limits=limits,
        )
        return Conversation(
            SYSTEM_PROMPT,
            brief,
            self.config.inference.context_window,
            self.config.inference.max_output_tokens,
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
                f"Objective: {step.objective}\n"
                "Call one of the tools (`search`, `read`, `edit`, `diff`, `verify`, `blocked`) "
                "instead of replying in prose."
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
                    update={
                        "pause_reason": PauseReason.MAX_ATTEMPTS_REACHED,
                        "summary": f"Failed candidate {self.failed_attempts} of "
                        f"{self.max_failed_attempts}; the step is paused. " + result.summary,
                    }
                )
            else:
                remaining = self.max_failed_attempts - self.failed_attempts
                result = result.model_copy(
                    update={
                        "summary": f"Failed candidate {self.failed_attempts} of "
                        f"{self.max_failed_attempts} ({remaining} remaining). " + result.summary,
                    }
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
