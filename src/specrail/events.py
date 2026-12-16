"""Redacted human-facing observability events for live terminal watching.

This module is strictly for developer visibility (``specrail watch`` and ``specrail qualify``).
It never alters MCP schemas, planner contracts, or the local agent's prompt and tools.
"""

from __future__ import annotations

import contextlib
import contextvars
import os
import re
import threading
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from pydantic import Field, JsonValue

from specrail.schemas import Contract, VerificationReport

_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07")
_SECRETS = (
    re.compile(
        r"(?i)\b(api[_-]?key|token|secret|password|authorization)(\s*[=:]\s*)(?:(?:bearer|basic)[ \t]+)?\S+"
    ),
    re.compile(r"\b(sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16})\b"),
)

MAX_EVENT_TEXT = 4000
MAX_PREVIEW_TEXT = 400


def redact(text: str, extra_secrets: tuple[str, ...] = ()) -> str:
    """Strip ANSI escape sequences and known secret patterns."""
    text = _ANSI.sub("", text)
    for secret in extra_secrets:
        if secret and secret != "EMPTY":
            text = text.replace(secret, "[redacted]")
    text = _SECRETS[0].sub(r"\1\2[redacted]", text)
    return _SECRETS[1].sub("[redacted]", text)


def _utcnow() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def _clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


def _sanitize(value: object, secrets: tuple[str, ...]) -> JsonValue:
    """Convert arbitrary data into bounded, redacted JSON-safe values."""
    if value is None or isinstance(value, bool | int | float):
        return value
    if isinstance(value, str):
        return _clip(redact(value, secrets), MAX_EVENT_TEXT)
    if isinstance(value, Path):
        return _clip(redact(str(value), secrets), MAX_EVENT_TEXT)
    if isinstance(value, dict):
        return {
            _clip(redact(str(k), secrets), 200): _sanitize(v, secrets) for k, v in value.items()
        }
    if isinstance(value, list | tuple | set | frozenset):
        items = list(value)
        if isinstance(value, set | frozenset):
            items = sorted(items, key=str)
        return [_sanitize(item, secrets) for item in items]
    return _clip(redact(str(value), secrets), MAX_EVENT_TEXT)


class EventKind(StrEnum):
    RUN_STARTED = "run_started"
    PHASE_CHANGED = "phase_changed"
    STEP_STARTED = "step_started"
    TEST_SUMMARY = "test_summary"
    VERIFY_STAGE = "verify_stage"
    VERIFY_FINISHED = "verify_finished"
    STEP_COMMITTED = "step_committed"
    RUN_PAUSED = "run_paused"
    RUN_STOPPED = "run_stopped"
    RUN_SUCCEEDED = "run_succeeded"
    LLM_WAITING = "llm_waiting"
    LLM_RESPONDED = "llm_responded"
    CONTEXT_COMPACTED = "context_compacted"
    TOOL_STARTED = "tool_started"
    TOOL_FINISHED = "tool_finished"
    AGENT_NOTICE = "agent_notice"


class RunEvent(Contract):
    ts: str
    seq: int = Field(ge=1)
    run_id: str
    step_id: str | None = None
    kind: EventKind
    data: dict[str, JsonValue] = Field(default_factory=dict)


@runtime_checkable
class EventSink(Protocol):
    def emit(self, kind: EventKind, *, step_id: str | None = None, **data: object) -> None: ...


class NullEventSink:
    def emit(self, kind: EventKind, *, step_id: str | None = None, **data: object) -> None:
        return None


class MemoryEventSink:
    def __init__(self, run_id: str = "test", secrets: tuple[str, ...] = ()) -> None:
        self.run_id = run_id
        self.secrets = secrets
        self.events: list[RunEvent] = []
        self._seq = 0
        self._lock = threading.Lock()

    def emit(self, kind: EventKind, *, step_id: str | None = None, **data: object) -> None:
        with self._lock:
            self._seq += 1
            sanitized = _sanitize(data, self.secrets)
            payload = sanitized if isinstance(sanitized, dict) else {}
            self.events.append(
                RunEvent(
                    ts=_utcnow(),
                    seq=self._seq,
                    run_id=self.run_id,
                    step_id=step_id,
                    kind=kind,
                    data=payload,
                )
            )


class CallbackEventSink:
    def __init__(
        self,
        callback: Callable[[RunEvent], None],
        *,
        run_id: str = "local",
        secrets: tuple[str, ...] = (),
    ) -> None:
        self._callback = callback
        self.run_id = run_id
        self.secrets = secrets
        self._seq = 0
        self._lock = threading.Lock()

    def emit(self, kind: EventKind, *, step_id: str | None = None, **data: object) -> None:
        with self._lock:
            self._seq += 1
            sanitized = _sanitize(data, self.secrets)
            payload = sanitized if isinstance(sanitized, dict) else {}
            event = RunEvent(
                ts=_utcnow(),
                seq=self._seq,
                run_id=self.run_id,
                step_id=step_id,
                kind=kind,
                data=payload,
            )
            self._callback(event)


class CompositeEventSink:
    def __init__(self, *sinks: EventSink) -> None:
        self._sinks = sinks

    def emit(self, kind: EventKind, *, step_id: str | None = None, **data: object) -> None:
        for sink in self._sinks:
            sink.emit(kind, step_id=step_id, **data)


def _last_seq(path: Path) -> int:
    if not path.exists():
        return 0
    count = 0
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if line.strip():
                    count += 1
    except OSError:
        return 0
    return count


class JsonlEventSink:
    """Thread-safe, bounded, append-only JSONL event writer inside a private run directory."""

    def __init__(
        self,
        path: Path,
        *,
        run_id: str,
        secrets: tuple[str, ...] = (),
        start_seq: int | None = None,
    ) -> None:
        self.path = path
        self.run_id = run_id
        self.secrets = secrets
        self._lock = threading.Lock()
        self._seq = _last_seq(path) if start_seq is None else start_seq

    def emit(self, kind: EventKind, *, step_id: str | None = None, **data: object) -> None:
        with self._lock:
            self._seq += 1
            sanitized = _sanitize(data, self.secrets)
            payload = sanitized if isinstance(sanitized, dict) else {}
            event = RunEvent(
                ts=_utcnow(),
                seq=self._seq,
                run_id=self.run_id,
                step_id=step_id,
                kind=kind,
                data=payload,
            )
            line = event.model_dump_json() + "\n"
            try:
                self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(line)
                    handle.flush()
            except OSError:
                # Observability must never abort an active run.
                return


_NULL_SINK = NullEventSink()
_CURRENT_SINK: contextvars.ContextVar[EventSink | None] = contextvars.ContextVar(
    "specrail_event_sink", default=None
)
_CURRENT_STEP_ID: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "specrail_event_step_id", default=None
)


def current_event_sink() -> EventSink:
    return _CURRENT_SINK.get() or _NULL_SINK


@contextlib.contextmanager
def bind_event_sink(sink: EventSink) -> Iterator[EventSink]:
    token = _CURRENT_SINK.set(sink)
    try:
        yield sink
    finally:
        _CURRENT_SINK.reset(token)


@contextlib.contextmanager
def bind_step_id(step_id: str | None) -> Iterator[None]:
    token = _CURRENT_STEP_ID.set(step_id)
    try:
        yield
    finally:
        _CURRENT_STEP_ID.reset(token)


def emit_event(
    kind: EventKind,
    *,
    step_id: str | None = None,
    sink: EventSink | None = None,
    **data: object,
) -> None:
    target = sink or current_event_sink()
    resolved_step = step_id if step_id is not None else _CURRENT_STEP_ID.get()
    target.emit(kind, step_id=resolved_step, **data)


def sink_for_control(control: object) -> EventSink:
    attached = getattr(control, "event_sink", None)
    if isinstance(attached, EventSink):
        return attached
    return current_event_sink()


def _assertion_summary(longrepr: str) -> str:
    cleaned = redact(longrepr).strip()
    if not cleaned:
        return ""
    lines = [line.strip() for line in cleaned.splitlines() if line.strip()]
    e_lines = [line[1:].strip() for line in lines if line.startswith("E ") or line == "E"]
    if e_lines:
        return _clip("; ".join(line for line in e_lines if line), 240)
    return _clip(lines[-1], 240)


def summarize_report(
    stage: str,
    report: VerificationReport,
    *,
    mandatory: frozenset[str] = frozenset(),
    duration_s: float | None = None,
) -> dict[str, Any]:
    """Build a compact, display-ready summary of a VerificationReport."""
    passed = 0
    failed = 0
    skipped = 0
    failing_cases: list[dict[str, str]] = []

    for node in report.collected:
        case = report.outcomes.get(node)
        if case is None:
            continue
        if case.passed:
            passed += 1
            continue
        bad_phase = next(
            (
                (when, phase)
                for when, phase in case.phases.items()
                if phase.outcome == "failed" or phase.wasxfail is not None
            ),
            None,
        )
        if bad_phase is not None:
            failed += 1
            when, phase = bad_phase
            if len(failing_cases) < 15:
                failing_cases.append(
                    {
                        "nodeid": node,
                        "when": when,
                        "summary": _assertion_summary(phase.longrepr)
                        or f"{phase.outcome} during {when}",
                        "detail": _clip(redact(phase.longrepr).strip(), 1500),
                    }
                )
        elif any(p.outcome == "skipped" for p in case.phases.values()):
            skipped += 1

    # Include any non-collected outcomes (e.g. session-level errors reported under outcomes)
    collected_set = set(report.collected)
    for node, case in report.outcomes.items():
        if node in collected_set or case.passed:
            continue
        for when, phase in case.phases.items():
            if (phase.outcome == "failed" or phase.wasxfail is not None) and len(
                failing_cases
            ) < 15:
                failing_cases.append(
                    {
                        "nodeid": node,
                        "when": when,
                        "summary": _assertion_summary(phase.longrepr)
                        or f"{phase.outcome} during {when}",
                        "detail": _clip(redact(phase.longrepr).strip(), 1500),
                    }
                )

    collect_errors = [
        {
            "nodeid": err.nodeid or "<session>",
            "summary": _assertion_summary(err.longrepr) or "collection error",
            "detail": _clip(redact(err.longrepr).strip(), 1500),
        }
        for err in report.collect_errors[:10]
    ]

    mandatory_cases = [
        {"nodeid": node, "passed": node in report.passed_ids} for node in sorted(mandatory)[:50]
    ]

    summary: dict[str, Any] = {
        "stage": stage,
        "exitstatus": report.exitstatus,
        "collected": len(report.collected),
        "passed": passed,
        "failed": failed,
        "skipped": skipped,
        "collect_errors": collect_errors,
        "failing_cases": failing_cases,
        "mandatory_cases": mandatory_cases,
    }
    if duration_s is not None:
        summary["duration_s"] = round(max(duration_s, 0.0), 2)
    return summary
