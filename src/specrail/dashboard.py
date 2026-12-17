"""Read-only presentation of a single run, shared by live watch and replay."""

from __future__ import annotations

import re
import subprocess
from collections import deque
from datetime import datetime
from typing import TYPE_CHECKING

from rich.panel import Panel
from rich.text import Text

from specrail.events import EventKind, RunEvent

if TYPE_CHECKING:
    from specrail.watch import RunRecord


def committed_changes(run: RunRecord) -> list[str]:
    """Measure the net commit range, including tests, without inspecting the checkout."""
    if not all(re.fullmatch("[0-9a-f]{40}", sha) for sha in (run.base_commit, run.current_commit)):
        return []
    try:
        result = subprocess.run(
            [
                "git",
                "-C",
                str(run.repo_path),
                "diff",
                "--no-ext-diff",
                "--no-textconv",
                "--no-renames",
                "--numstat",
                "-z",
                run.base_commit,
                run.current_commit,
                "--",
            ],
            capture_output=True,
            timeout=4,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    added = removed = 0
    paths = []
    for entry in result.stdout.split(b"\0"):
        if not entry:
            continue
        plus, minus, name = entry.split(b"\t", 2)
        if plus.isdigit():
            added += int(plus)
            removed += int(minus)
        paths.append("".join(c if c.isprintable() else "?" for c in name.decode(errors="replace")))
    lines = [f"Committed files  {len(paths)}   +{added} -{removed}"]
    lines.extend(f"  {path}" for path in paths[:10])
    if len(paths) > 10:
        lines.append(f"  … and {len(paths) - 10} more")
    return lines


def local_time(iso_ts: str) -> str:
    try:
        dt = datetime.fromisoformat(iso_ts)
        return dt.astimezone().strftime("%H:%M:%S")
    except ValueError:
        return iso_ts[11:19] if len(iso_ts) >= 19 else iso_ts


def elapsed(run: RunRecord) -> str:
    start = datetime.fromisoformat(run.created_at)
    end = (
        datetime.now(start.tzinfo)
        if run.state in {"running", "preparing"}
        else datetime.fromisoformat(run.updated_at)
    )
    minutes, seconds = divmod(max(0, int((end - start).total_seconds())), 60)
    return f"{minutes:02}:{seconds:02}"


class RunView:
    def __init__(self) -> None:
        self.activity: deque[str] = deque(maxlen=12)
        self.model = ""
        self.context = ""
        self.attempts = ""
        self.tokens = 0
        self.edited: set[str] = set()
        self.tests = ""
        self.regression = ""
        self.goal = ""

    def observe(self, event: RunEvent) -> None:
        d = event.data
        kind = event.kind
        message = kind.value.replace("_", " ")
        if kind == EventKind.RUN_STARTED:
            self.model = str(d.get("model_id") or "")
            self.goal = str(d.get("goal") or "")
        elif kind == EventKind.PHASE_CHANGED:
            message = str(d.get("phase", "")).replace("_", " ")
            if message == "implementing":
                self.context = ""
        elif kind == EventKind.LLM_WAITING:
            message = f"Turn {d.get('turn')} · waiting for model"
            self.context = f"Context ~{d.get('estimated_tokens')}/{d.get('context_limit')}"
        elif kind == EventKind.LLM_RESPONDED:
            self.tokens += sum(
                n
                for n in (d.get("prompt_tokens"), d.get("completion_tokens"))
                if isinstance(n, int)
            )
            message = f"Turn {d.get('turn')} · {d.get('tool_calls')} tool calls"
        elif kind == EventKind.TOOL_STARTED:
            return
        elif kind == EventKind.TOOL_FINISHED:
            if d.get("tool") == "verify" and d.get("ok"):
                return
            path = d.get("path")
            if d.get("edited") and isinstance(path, str):
                self.edited.add(path)
            mark = "✓" if d.get("ok") else "✗"
            message = f"{mark} {d.get('tool')}  {d.get('path') or d.get('error') or ''}"
        elif kind == EventKind.TEST_SUMMARY:
            stage = str(d.get("stage"))
            counts = f"{d.get('passed')}/{d.get('collected')} passed"
            self.tests = f"{stage} · {counts}"
            if stage == "regression":
                self.regression = counts
            message = self.tests
        elif kind == EventKind.VERIFY_STAGE:
            if d.get("status") == "passed":
                return
            message = f"{d.get('stage')} · {d.get('status')}"
        elif kind == EventKind.VERIFY_FINISHED:
            message = f"Verification {d.get('outcome')}"
        elif kind == EventKind.STEP_COMMITTED:
            message = f"Committed {event.step_id} · {str(d.get('commit'))[:8]}"
        elif kind in (EventKind.RUN_PAUSED, EventKind.RUN_STOPPED):
            message = str(d.get("summary") or d.get("reason") or message)
        if "failed_attempts" in d and "max_attempts" in d:
            self.attempts = f"Failed attempts {d['failed_attempts']}/{d['max_attempts']}"
        self.activity.append(f"{local_time(event.ts)}  {' '.join(message.split())}")

    def panel(self, run: RunRecord, width: int, height: int) -> Panel:
        done = run.active_step_index
        size = max(5, min(30, width - 27))
        filled = min(size, size * done // max(1, run.total_steps))
        color = {"succeeded": "green", "paused": "yellow", "stopped": "red"}.get(run.state, "cyan")
        body = Text(no_wrap=True, overflow="ellipsis")
        body.append(
            f"{run.state.upper()}   {elapsed(run)}   {run.repo_path.name}", style=f"bold {color}"
        )
        body.append(f"   {run.run_id[:8]}", style="dim")
        if height >= 14:
            if self.goal:
                body.append("\n" + " ".join(self.goal.split()))
            if self.model:
                body.append("\n" + self.model, style="dim")
        body.append("\n" + "━" * filled, style="green")
        body.append("─" * (size - filled), style="dim")
        body.append(f"  {done}/{run.total_steps} committed")
        if height >= 14:
            start = max(0, min(done - 1, len(run.steps) - 4))
            for i, step in enumerate(run.steps[start : start + 4], start):
                mark, style = (
                    ("✓", "green")
                    if i < done
                    else ("▶", "bold cyan")
                    if i == done
                    else ("·", "dim")
                )
                body.append(f"\n{mark} {step}", style=style)
        if self.tests:
            body.append("\nTests   " + self.tests)
        if self.tokens:
            body.append(f"\nTokens  {self.tokens:,} total")
        if self.edited:
            body.append(f"   Files edited  {len(self.edited)}")
        if self.context or self.attempts:
            body.append("\n" + "   ".join(filter(None, (self.context, self.attempts))))
        if run.pause_reason:
            body.append("\nPaused · " + run.pause_reason, style="yellow")
        remaining = height - body.plain.count("\n") - 5
        if run.state in {"succeeded", "stopped"}:
            remaining = min(5, remaining)
        if remaining > 0 and self.activity:
            body.append("\nWorker activity", style="bold cyan")
            for item in list(self.activity)[-remaining:]:
                body.append("\n" + item[:10], style="dim")
                body.append(item[10:])
        return Panel(
            body,
            title="SpecRail",
            subtitle="Ctrl+C to detach" if run.state not in {"succeeded", "stopped"} else None,
            border_style=color,
        )

    def summary(self, run: RunRecord) -> list[str]:
        lines = [
            f"{run.state.upper()} · {run.repo_path.name} · {elapsed(run)} elapsed",
            f"Steps committed  {run.active_step_index}/{run.total_steps}",
        ]
        if self.regression:
            lines.append(f"Last regression  {self.regression}")
        if self.tokens:
            lines.append(f"Reported tokens  {self.tokens:,}")
        lines.extend(committed_changes(run))
        lines.extend([f"Branch  {run.branch_name}", f"Commit  {run.current_commit[:8]}"])
        if run.base_commit != run.current_commit:
            lines.append(f"git diff {run.base_commit[:8]}..{run.current_commit[:8]}")
        return lines
