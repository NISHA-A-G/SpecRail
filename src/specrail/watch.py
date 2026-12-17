"""Human-only terminal event renderer, run discovery, and live tailer."""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO

from rich.console import Console
from rich.live import Live
from rich.text import Text

from specrail.dashboard import RunView, local_time
from specrail.events import EventKind, RunEvent


def supports_color(stream: TextIO, *, no_color: bool = False) -> bool:
    if no_color or os.environ.get("NO_COLOR") is not None:
        return False
    if os.environ.get("TERM") == "dumb":
        return False
    isatty = getattr(stream, "isatty", None)
    return bool(callable(isatty) and isatty())


class _Style:
    def __init__(self, enabled: bool) -> None:
        self.enabled = enabled

    def _wrap(self, code: str, text: str) -> str:
        if not self.enabled:
            return text
        return f"\x1b[{code}m{text}\x1b[0m"

    def dim(self, text: str) -> str:
        return self._wrap("2", text)

    def bold(self, text: str) -> str:
        return self._wrap("1", text)

    def cyan(self, text: str) -> str:
        return self._wrap("36", text)

    def green(self, text: str) -> str:
        return self._wrap("32", text)

    def red(self, text: str) -> str:
        return self._wrap("31", text)

    def yellow(self, text: str) -> str:
        return self._wrap("33", text)

    def blue(self, text: str) -> str:
        return self._wrap("34", text)


def _fmt_duration_s(seconds: float) -> str:
    total = max(round(seconds), 0)
    mins, secs = divmod(total, 60)
    hours, mins = divmod(mins, 60)
    if hours:
        return f"{hours}h{mins:02d}m{secs:02d}s"
    if mins:
        return f"{mins}m{secs:02d}s"
    return f"{secs}s"


def _fmt_tokens(count: int) -> str:
    if count >= 1000:
        return f"{count / 1000:.1f}k"
    return str(count)


def _as_int(value: object, default: int = 0) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else default


def _as_float(value: object, default: float = 0.0) -> float:
    if isinstance(value, int | float) and not isinstance(value, bool):
        return float(value)
    return default


def _as_str(value: object, default: str = "") -> str:
    return value if isinstance(value, str) else default


def _as_str_list(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str)]


def _as_dict_list(value: object) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]


class EventRenderer:
    """Formats redacted RunEvents into a clean, readable terminal timeline."""

    def __init__(
        self,
        stream: TextIO,
        *,
        color: bool | None = None,
        diffs: bool = False,
        verbose: bool = False,
        raw: bool = False,
    ) -> None:
        self.stream = stream
        self.style = _Style(supports_color(stream) if color is None else color)
        self.console = (
            Console(file=stream, color_system="standard" if self.style.enabled else None)
            if stream.isatty()
            else None
        )
        self.diffs = diffs
        self.verbose = verbose
        self.raw = raw
        self._total_steps: int | None = None
        self._step_index: int | None = None
        self._announced_step: str | None = None
        self._turn_total_tools = 0
        self._turn_seen_tools = 0
        self._inside_verify = False

    def render(self, event: RunEvent) -> None:
        if self.raw:
            self.stream.write(event.model_dump_json() + "\n")
            self.stream.flush()
            return

        handler = _HANDLERS.get(event.kind)
        if handler is not None:
            handler(self, event)
            self.stream.flush()

    def write_line(self, text: str = "") -> None:
        if self.console is None:
            self.stream.write(text + "\n")
            return
        line = Text.from_ansi(text)
        indent = len(line.plain) - len(line.plain.lstrip(" "))
        width = self.console.width
        pad = min(indent + 2, width // 4)
        if line.cell_len <= width:
            self.console.print(line)
            return
        line.rstrip()
        line = line[min(indent, pad) :]
        for index, part in enumerate(line.wrap(self.console, max(1, width - pad))):
            self.console.print(Text(" " * (pad if index else min(indent, pad))) + part)

    def _rule(self) -> None:
        width = min(96, self.console.width) if self.console else 74
        self.write_line(self.style.dim("━" * width))

    def write_summary(self, view: RunView, run: RunRecord) -> None:
        title, *details = view.summary(run)
        self._rule()
        tone = self.style.green if run.state == "succeeded" else self.style.yellow
        self.write_line(tone(self.style.bold(title)))
        for detail in details:
            self.write_line(self.style.cyan(detail) if detail.startswith("git diff ") else detail)
        self._rule()
        self.stream.flush()

    def write_notice(self, text: str, *, tone: str = "dim") -> None:
        if self.raw:
            sys.stderr.write(text + "\n")
            sys.stderr.flush()
            return
        if tone == "yellow":
            self.write_line(self.style.yellow(text))
        elif tone == "red":
            self.write_line(self.style.red(text))
        elif tone == "green":
            self.write_line(self.style.green(text))
        else:
            self.write_line(self.style.dim(text))
        self.stream.flush()

    def _prefix(self, event: RunEvent, badge: str) -> str:
        return f"{self.style.dim(local_time(event.ts))}  {badge}"

    def _step_label(self, step_id: str | None, *, uppercase_prefix: bool = False) -> str:
        prefix = "STEP" if uppercase_prefix else "Step"
        if self._step_index is not None and self._total_steps is not None:
            pos = f"{self._step_index + 1}/{self._total_steps}"
            return f"{prefix} {pos} [{step_id}]" if step_id else f"{prefix} {pos}"
        return f"{prefix} [{step_id}]" if step_id else prefix

    def _tree_branch(self, *, final: bool = False) -> str:
        branch = "└─" if final else "├─"
        return f"{' ' * 10}{self.style.dim(branch)} "

    def _tree_pad(self) -> str:
        return " " * 13

    def _on_run_started(self, event: RunEvent) -> None:
        d = event.data
        branch = _as_str(d.get("branch"), "?")
        goal = _as_str(d.get("goal"))
        total = _as_int(d.get("total_steps"), 0)
        if total > 0:
            self._total_steps = total
        step_info = f" · {total} step{'s' if total != 1 else ''}" if total else ""
        self._rule()
        self.write_line(
            self.style.bold(f"Run {event.run_id[:8]}")
            + f" · branch {self.style.cyan(branch)}{step_info}"
        )
        if goal:
            self.write_line(f"Goal: {goal}")
        self._rule()

    def _on_phase_changed(self, event: RunEvent) -> None:
        d = event.data
        phase = _as_str(d.get("phase"))
        if "total_steps" in d:
            self._total_steps = _as_int(d.get("total_steps"), 0) or self._total_steps
        if "step_index" in d:
            self._step_index = _as_int(d.get("step_index"), 0)

        if phase == "creating_worktree":
            base = _as_str(d.get("base_commit"))[:8]
            self.write_line(
                self._prefix(
                    event,
                    self.style.cyan("● WORKTREE  ") + f"Creating worktree at {base or 'base'}…",
                )
            )
        elif phase == "baseline":
            self.write_line(
                self._prefix(event, self.style.cyan("● BASELINE  ") + "Running full pytest suite…")
            )
        elif phase == "pre_edit":
            new_tests = _as_str_list(d.get("new_tests"))
            detail = f" (materialized {', '.join(new_tests)})" if new_tests else ""
            self.write_line(
                self._prefix(
                    event,
                    self.style.cyan("● PRE-EDIT  ")
                    + f"{self._step_label(event.step_id)} · checking starting tests{detail}…",
                )
            )
        elif phase == "implementing":
            self._announced_step = event.step_id
            self._turn_total_tools = 0
            self._turn_seen_tools = 0
            objective = _as_str(d.get("objective"))
            failed = _as_int(d.get("failed_attempts"))
            max_att = _as_int(d.get("max_attempts"), 3)
            remaining = _fmt_duration_s(_as_float(d.get("remaining_s")))
            self.write_line()
            step_banner = f"● {self._step_label(event.step_id, uppercase_prefix=True)}"
            self.write_line(
                self._prefix(
                    event,
                    self.style.bold(self.style.cyan(step_banner))
                    + self.style.dim(f" · budget {remaining} · attempts {failed}/{max_att}"),
                )
            )
            if objective:
                self.write_line(f"{self._tree_pad()}Objective: {objective}")
        elif phase == "committing":
            paths = _as_str_list(d.get("changed_paths"))
            cached_note = " (cached)" if d.get("cached") else ""
            files = f" ({', '.join(paths)})" if paths else ""
            self.write_line(
                self._prefix(
                    event,
                    self.style.cyan("● COMMIT    ")
                    + f"Staging verified changes{cached_note}{files}…",
                )
            )
        elif phase == "plan_revised":
            rev = _as_int(d.get("revision"))
            reason = _as_str(d.get("reason"))
            reset = " (active step reset)" if d.get("active_assignment_changed") else ""
            self.write_line(
                self._prefix(
                    event,
                    self.style.yellow("✎ REVISED   ") + f"Revision {rev}{reset}: {reason}",
                )
            )
        elif phase == "resuming":
            rev = _as_int(d.get("revision"))
            ext = _as_int(d.get("extend_budget_s"))
            ext_str = f" (+{_fmt_duration_s(ext)} budget)" if ext > 0 else ""
            self.write_line(
                self._prefix(
                    event,
                    self.style.cyan("▶ RESUMING  ") + f"Revision {rev}{ext_str}",
                )
            )

    def _on_step_started(self, event: RunEvent) -> None:
        d = event.data
        writes = _as_str_list(d.get("writes"))
        existing_tests = _as_str_list(d.get("existing_tests"))
        new_tests = _as_str_list(d.get("new_tests"))
        if event.step_id != self._announced_step:
            self._announced_step = event.step_id
            budget = _fmt_duration_s(_as_float(d.get("budget_s")))
            self.write_line()
            step_banner = f"● {self._step_label(event.step_id, uppercase_prefix=True)}"
            self.write_line(
                self._prefix(
                    event,
                    self.style.bold(self.style.cyan(step_banner))
                    + self.style.dim(f" · budget {budget}"),
                )
            )
            objective = _as_str(d.get("objective"))
            if objective:
                self.write_line(f"{self._tree_pad()}Objective: {objective}")
        if writes:
            self.write_line(
                f"{self._tree_pad()}{self.style.dim('Allowed writes:')} {', '.join(writes)}"
            )
        tests_count = len(existing_tests) + len(new_tests)
        if tests_count:
            parts = []
            if existing_tests:
                parts.append(f"{len(existing_tests)} existing")
            if new_tests:
                parts.append(f"{len(new_tests)} new module(s)")
            self.write_line(f"{self._tree_pad()}{self.style.dim('Checks:')} {', '.join(parts)}")

    def _on_context_compacted(self, event: RunEvent) -> None:
        d = event.data
        shortened = _as_int(d.get("shortened"))
        est = _fmt_tokens(_as_int(d.get("estimated_tokens")))
        self.write_line(
            self._prefix(
                event,
                self.style.dim(f"↺ COMPACT   Trimmed {shortened} older outputs (~{est} tok)"),
            )
        )

    def _on_llm_waiting(self, event: RunEvent) -> None:
        d = event.data
        turn = _as_int(d.get("turn"))
        est = _fmt_tokens(_as_int(d.get("estimated_tokens")))
        limit = _fmt_tokens(_as_int(d.get("context_limit")))
        self.write_line()
        self.write_line(
            self._prefix(
                event,
                self.style.dim(f"⟳ Turn {turn:<4} Waiting for model… (~{est} / {limit} tok)"),
            )
        )

    def _on_llm_responded(self, event: RunEvent) -> None:
        d = event.data
        turn = _as_int(d.get("turn"))
        dur_s = _as_int(d.get("duration_ms")) / 1000.0
        ptok = _fmt_tokens(_as_int(d.get("prompt_tokens")))
        ctok = _fmt_tokens(_as_int(d.get("completion_tokens")))
        tools = _as_int(d.get("tool_calls"))
        self._turn_total_tools = tools
        self._turn_seen_tools = 0
        self._inside_verify = False
        action = f"{tools} tool(s)" if tools else "prose reply"
        self.write_line(
            self._prefix(
                event,
                self.style.blue(f"◀ Turn {turn:<4}")
                + f" {dur_s:.1f}s · {ptok}→{ctok} tok · {action}",
            )
        )

    def _on_tool_started(self, event: RunEvent) -> None:
        d = event.data
        tool = _as_str(d.get("tool"))
        if tool != "verify":
            return
        self._inside_verify = True
        self._turn_seen_tools += 1
        final = self._turn_total_tools > 0 and self._turn_seen_tools >= self._turn_total_tools
        summary = _as_str(d.get("summary"))
        self.write_line(
            f'{self._tree_branch(final=final)}{self.style.bold(f"{'verify':<9}")} "{summary}"'
        )

    def _on_tool_finished(self, event: RunEvent) -> None:
        d = event.data
        tool = _as_str(d.get("tool"))
        ok = bool(d.get("ok", True))
        dur_ms = _as_int(d.get("duration_ms"))
        if tool == "verify":
            self._inside_verify = False
            if not ok:
                err = _as_str(d.get("error"))
                self.write_line(f"{self._tree_pad()}{self.style.red('ERROR:')} {err}")
            return

        self._turn_seen_tools += 1
        final = self._turn_total_tools > 0 and self._turn_seen_tools >= self._turn_total_tools
        branch = self._tree_branch(final=final)

        if not ok:
            err = _as_str(d.get("error"), "failed")
            self.write_line(f"{branch}{self.style.red(f'{tool:<9}')} {self.style.red(err)}")
            return

        if tool == "search":
            query = _as_str(d.get("query"))
            path = _as_str(d.get("path"), ".")
            total = _as_int(d.get("total_hits"))
            where = f" in {path}" if path != "." else ""
            outcome = f"{total} hit(s)" if total else "no matches"
            tag = self.style.bold(f"{'search':<9}")
            self.write_line(
                f'{branch}{tag} "{query}"{where}  ' + self.style.dim(f"→ {outcome} ({dur_ms}ms)")
            )
        elif tool == "read":
            path = _as_str(d.get("path"))
            tag = self.style.bold(f"{'read':<9}")
            if d.get("is_dir"):
                count = _as_int(d.get("file_count"))
                self.write_line(f"{branch}{tag} {path}/  " + self.style.dim(f"→ {count} file(s)"))
            else:
                start = _as_int(d.get("start_line"), 1)
                end = _as_int(d.get("end_line"), 1)
                total_lines = _as_int(d.get("total_lines"))
                self.write_line(
                    f"{branch}{tag} {path}:{start}-{end}  "
                    + self.style.dim(f"→ {end - start + 1}/{total_lines} lines")
                )
        elif tool == "edit":
            path = _as_str(d.get("path"))
            op = _as_str(d.get("operation"), "edit")
            added = _as_int(d.get("added_lines"))
            removed = _as_int(d.get("removed_lines"))
            delta = self.style.green(f"+{added}") + " / " + self.style.red(f"-{removed}")
            tag = self.style.bold(f"{'edit':<9}")
            self.write_line(f"{branch}{tag} {path} ({op})  → {delta}")
            modified = _as_str_list(d.get("modified_files"))
            if modified:
                self.write_line(
                    f"{self._tree_pad()}{self.style.dim('Modified:')} {', '.join(modified)}"
                )
            diff_text = _as_str(d.get("diff"))
            if self.diffs and diff_text:
                for line in diff_text.splitlines():
                    if line.startswith(("+++", "---", "@@")):
                        self.write_line(f"{self._tree_pad()}  {self.style.dim(line)}")
                    elif line.startswith("+"):
                        self.write_line(f"{self._tree_pad()}  {self.style.green(line)}")
                    elif line.startswith("-"):
                        self.write_line(f"{self._tree_pad()}  {self.style.red(line)}")
                    else:
                        self.write_line(f"{self._tree_pad()}  {line}")
        elif tool == "diff":
            target = _as_str(d.get("path")) or "all allowed files"
            state = "changes present" if d.get("has_changes") else "no changes"
            tag = self.style.bold(f"{'diff':<9}")
            self.write_line(f"{branch}{tag} {target}  " + self.style.dim(f"→ {state}"))
        elif tool == "blocked":
            reason = _as_str(d.get("reason"))
            missing = _as_str_list(d.get("missing_paths"))
            extra = f" (missing: {', '.join(missing)})" if missing else ""
            tag = self.style.yellow(f"{'blocked':<9}")
            self.write_line(f"{branch}{tag} {reason}{extra}")
        else:
            self.write_line(f"{branch}{tool:<9} ({dur_ms}ms)")

    def _on_verify_stage(self, event: RunEvent) -> None:
        d = event.data
        stage = _as_str(d.get("stage"))
        status = _as_str(d.get("status"))
        pad = self._tree_pad() if self._inside_verify else f"{' ' * 10}  "
        if stage == "scope" and status == "passed":
            files = _as_str_list(d.get("changed_paths"))
            self.write_line(
                f"{pad}{self.style.dim('stage 1/4')}  scope & syntax OK ({len(files)} file(s))"
            )
        elif stage in {"scope", "syntax"} and status != "started":
            summary = _as_str(d.get("summary"))
            self.write_line(f"{pad}{self.style.red('stage 1/4')}  {status.upper()}: {summary}")
        elif stage == "focused" and status == "started":
            selectors = _as_str_list(d.get("selectors"))
            self.write_line(
                f"{pad}{self.style.dim('stage 2/4')}  running focused checks ({len(selectors)} selector(s))…"
            )
        elif stage == "regression" and status == "started":
            self.write_line(f"{pad}{self.style.dim('stage 3/4')}  running full regression suite…")
        elif stage == "control":
            if status == "started":
                reason = _as_str(d.get("reason"))
                self.write_line(
                    f"{pad}{self.style.yellow('control')}    candidate {reason}; checking checkpoint…"
                )
            else:
                summary = _as_str(d.get("summary")).splitlines()[0] if d.get("summary") else status
                self.write_line(f"{pad}{self.style.yellow('control')}    {status}: {summary}")

    def _on_test_summary(self, event: RunEvent) -> None:
        d = event.data
        stage = _as_str(d.get("stage"))
        collected = _as_int(d.get("collected"))
        passed = _as_int(d.get("passed"))
        failed = _as_int(d.get("failed"))
        skipped = _as_int(d.get("skipped"))
        exitstatus = _as_int(d.get("exitstatus"))
        dur_s = _as_float(d.get("duration_s"))
        collect_errors = _as_dict_list(d.get("collect_errors"))
        failing_cases = _as_dict_list(d.get("failing_cases"))
        mandatory_cases = _as_dict_list(d.get("mandatory_cases"))

        counts = f"{passed}/{collected} passed"
        if failed:
            counts += f", {failed} failed"
        if skipped:
            counts += f", {skipped} skipped"
        if collect_errors:
            counts += f", {len(collect_errors)} collect error(s)"
        dur_note = f" ({dur_s:.1f}s)" if "duration_s" in d else ""

        if stage == "baseline":
            ok = exitstatus == 0 and not collect_errors and collected > 0
            badge = self.style.green("✓ BASELINE  ") if ok else self.style.red("✗ BASELINE  ")
            self.write_line(self._prefix(event, badge + f"{counts}{dur_note}"))
            self._write_failures(self._tree_pad(), collect_errors, failing_cases)
            return

        if stage == "pre_edit":
            badge = (
                self.style.red("✗ PRE-EDIT  ")
                if (failed or (collect_errors and not mandatory_cases and collected == 0))
                else self.style.cyan("✓ PRE-EDIT  ")
            )
            self.write_line(self._prefix(event, badge + f"{counts}{dur_note}"))
            for err in collect_errors:
                self.write_line(
                    f"{self._tree_pad()}{self.style.dim('collect')} {err.get('nodeid')}: {err.get('summary')}"
                )
            self._write_failures(self._tree_pad(), [], failing_cases)
            return

        pad = self._tree_pad() if self._inside_verify else f"{' ' * 10}  "
        ok = exitstatus == 0 and failed == 0 and not collect_errors
        label = "focused   " if stage == "focused" else "regression"
        colored = self.style.green(counts) if ok else self.style.red(counts)
        self.write_line(f"{pad}{self.style.dim(label)} {colored}{self.style.dim(dur_note)}")

        if stage == "focused" and mandatory_cases:
            for item in mandatory_cases:
                nodeid = _as_str(item.get("nodeid"))
                mark = self.style.green("✓") if item.get("passed") else self.style.red("✗")
                self.write_line(f"{pad}  {mark} {nodeid}")
        self._write_failures(pad + "  ", collect_errors, failing_cases)

    def _write_failures(
        self,
        indent: str,
        collect_errors: list[dict[str, Any]],
        failing_cases: list[dict[str, Any]],
    ) -> None:
        for err in collect_errors:
            nodeid = _as_str(err.get("nodeid"), "<session>")
            summary = _as_str(err.get("summary"))
            self.write_line(f"{indent}{self.style.red('✗')} {nodeid} (collection)")
            if summary:
                self.write_line(f"{indent}  {self.style.dim(summary)}")
            if self.verbose and _as_str(err.get("detail")):
                for line in _as_str(err.get("detail")).splitlines():
                    self.write_line(f"{indent}    {self.style.dim(line)}")
        for case in failing_cases:
            nodeid = _as_str(case.get("nodeid"))
            when = _as_str(case.get("when"), "call")
            summary = _as_str(case.get("summary"))
            self.write_line(f"{indent}{self.style.red('✗')} {nodeid} [{when}]")
            if summary:
                self.write_line(f"{indent}  {self.style.red(summary)}")
            if self.verbose and _as_str(case.get("detail")):
                for line in _as_str(case.get("detail")).splitlines():
                    self.write_line(f"{indent}    {self.style.dim(line)}")

    def _on_verify_finished(self, event: RunEvent) -> None:
        d = event.data
        outcome = _as_str(d.get("outcome"))
        stage = _as_str(d.get("stage"))
        cached = bool(d.get("cached"))
        if outcome == "no_change":
            self.write_line(
                self._prefix(
                    event,
                    self.style.yellow("! VERIFY    ")
                    + "Rejected (no authorized source changes; 0 attempts used)",
                )
            )
            return
        if cached:
            badge = (
                self.style.green("✓ VERIFY    ")
                if outcome == "passed"
                else self.style.yellow("! VERIFY    ")
            )
            self.write_line(
                self._prefix(
                    event,
                    badge + f"Cached {outcome.upper()} (unchanged candidate; 0 attempts used)",
                )
            )
            return
        if outcome == "passed":
            summary = _as_str(d.get("summary"))
            self.write_line(self._prefix(event, self.style.green("✓ VERIFY    ") + summary))
        elif outcome == "failed":
            failed = _as_int(d.get("failed_attempts"))
            max_att = _as_int(d.get("max_attempts"), 3)
            self.write_line(
                self._prefix(
                    event,
                    self.style.red("✗ VERIFY    ")
                    + f"FAILED at {stage} (attempt {failed}/{max_att})",
                )
            )
        else:
            self.write_line(
                self._prefix(
                    event,
                    self.style.yellow("! VERIFY    ") + f"{outcome.upper()} at {stage}",
                )
            )

    def _on_step_committed(self, event: RunEvent) -> None:
        d = event.data
        commit = _as_str(d.get("commit"))[:8]
        paths = _as_str_list(d.get("changed_paths"))
        tests = _as_int(d.get("accepted_tests"))
        files = ", ".join(paths) if paths else "tests only"
        self.write_line(
            self._prefix(
                event,
                self.style.green("✓ COMMITTED ")
                + f"[{event.step_id}] at {commit} ({files}; {tests} mandatory test(s))",
            )
        )

    def _on_run_paused(self, event: RunEvent) -> None:
        d = event.data
        reason = _as_str(d.get("reason"))
        summary = _as_str(d.get("summary"))
        self.write_line()
        self.write_line(self._prefix(event, self.style.yellow(f"⏸ PAUSED    {reason}")))
        for line in summary.splitlines()[:12]:
            if line.strip():
                self.write_line(f"{self._tree_pad()}{line}")

    def _on_run_stopped(self, event: RunEvent) -> None:
        d = event.data
        reason = _as_str(d.get("reason"), "user_requested")
        commit = _as_str(d.get("commit"))[:8]
        self.write_line()
        self.write_line(
            self._prefix(
                event,
                self.style.yellow("■ STOPPED   ") + f"{reason} (checkpoint {commit})",
            )
        )

    def _on_run_succeeded(self, event: RunEvent) -> None:
        d = event.data
        branch = _as_str(d.get("branch"))
        commit = _as_str(d.get("commit"))[:8]
        self.write_line()
        self._rule()
        self.write_line(
            self._prefix(
                event,
                self.style.green("✓ SUCCEEDED ")
                + f"Branch {self.style.bold(branch)} ready at {commit}",
            )
        )
        self._rule()

    def _on_agent_notice(self, event: RunEvent) -> None:
        d = event.data
        notice = _as_str(d.get("notice"))
        if notice == "prose_no_changes":
            msg = "Model replied without tool calls and no files changed; prompting to use tools"
        elif notice == "prose_auto_verify":
            msg = "Model replied without tool calls; running automatic verify"
        elif notice == "idle_warning":
            turns = _as_int(d.get("idle_turns"))
            msg = f"{turns} turns without edits; warned model to edit, verify, or report blocked"
        else:
            msg = notice
        self.write_line(self._prefix(event, self.style.yellow("! NOTICE    ") + msg))


_HANDLERS: dict[EventKind, Callable[[EventRenderer, RunEvent], None]] = {
    EventKind.RUN_STARTED: EventRenderer._on_run_started,
    EventKind.PHASE_CHANGED: EventRenderer._on_phase_changed,
    EventKind.STEP_STARTED: EventRenderer._on_step_started,
    EventKind.CONTEXT_COMPACTED: EventRenderer._on_context_compacted,
    EventKind.LLM_WAITING: EventRenderer._on_llm_waiting,
    EventKind.LLM_RESPONDED: EventRenderer._on_llm_responded,
    EventKind.TOOL_STARTED: EventRenderer._on_tool_started,
    EventKind.TOOL_FINISHED: EventRenderer._on_tool_finished,
    EventKind.VERIFY_STAGE: EventRenderer._on_verify_stage,
    EventKind.TEST_SUMMARY: EventRenderer._on_test_summary,
    EventKind.VERIFY_FINISHED: EventRenderer._on_verify_finished,
    EventKind.STEP_COMMITTED: EventRenderer._on_step_committed,
    EventKind.RUN_PAUSED: EventRenderer._on_run_paused,
    EventKind.RUN_STOPPED: EventRenderer._on_run_stopped,
    EventKind.RUN_SUCCEEDED: EventRenderer._on_run_succeeded,
    EventKind.AGENT_NOTICE: EventRenderer._on_agent_notice,
}


# ---------------------------------------------------------------- run lookup & tailing


@dataclass(frozen=True)
class RunRecord:
    run_id: str
    repo_path: Path
    branch_name: str
    state: str
    active_step_index: int
    total_steps: int
    steps: tuple[str, ...]
    base_commit: str
    current_commit: str
    pause_reason: str | None
    created_at: str
    updated_at: str


def detect_git_root(cwd: Path | None = None) -> Path | None:
    try:
        done = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if done.returncode != 0 or not done.stdout.strip():
        return None
    return Path(done.stdout.strip()).resolve()


def _connect_readonly(db_path: Path) -> sqlite3.Connection | None:
    if not db_path.exists():
        return None
    conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=2.0)
    conn.row_factory = sqlite3.Row
    return conn


def _row_to_record(conn: sqlite3.Connection, row: sqlite3.Row) -> RunRecord:
    plan_row = conn.execute(
        "SELECT plan_json FROM plan_revisions WHERE run_id = ? AND revision = ?",
        (row["run_id"], row["current_revision"]),
    ).fetchone()
    steps: tuple[str, ...] = ()
    if plan_row is not None:
        with contextlib.suppress(ValueError, TypeError):
            steps = tuple(
                str(step["id"]) for step in json.loads(plan_row["plan_json"]).get("steps", ())
            )
    return RunRecord(
        run_id=str(row["run_id"]),
        repo_path=Path(str(row["repo_path"])),
        branch_name=str(row["branch_name"]),
        state=str(row["state"]),
        active_step_index=int(row["active_step_index"]),
        total_steps=len(steps),
        steps=steps,
        base_commit=str(row["base_commit"]),
        current_commit=str(row["current_commit"]),
        pause_reason=str(row["pause_reason"]) if row["pause_reason"] else None,
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


def list_runs(
    state_dir: Path, *, repo_path: Path | None = None, limit: int = 20
) -> list[RunRecord]:
    conn = _connect_readonly(state_dir / "specrail.sqlite3")
    if conn is None:
        return []
    try:
        sql = "SELECT * FROM runs"
        args: list[Any] = []
        if repo_path is not None:
            sql += " WHERE repo_path = ?"
            args.append(str(repo_path.resolve()))
        sql += " ORDER BY updated_at DESC, created_at DESC LIMIT ?"
        args.append(limit)
        rows = conn.execute(sql, args).fetchall()
        return [_row_to_record(conn, row) for row in rows]
    finally:
        conn.close()


def resolve_run(
    state_dir: Path,
    run_id_or_prefix: str | None = None,
    *,
    repo_path: Path | None = None,
    preferred_repo: Path | None = None,
    last: bool = False,
) -> RunRecord | None:
    db_path = state_dir / "specrail.sqlite3"
    conn = _connect_readonly(db_path)
    if conn is None:
        if run_id_or_prefix:
            raise LookupError(f"No SpecRail runs found in {state_dir}")
        return None
    try:
        if run_id_or_prefix:
            rows = conn.execute(
                "SELECT * FROM runs WHERE substr(run_id, 1, length(?)) = ? ORDER BY created_at DESC",
                (run_id_or_prefix, run_id_or_prefix),
            ).fetchall()
            if not rows:
                raise LookupError(f"No run matching {run_id_or_prefix!r}")
            exact = [r for r in rows if r["run_id"] == run_id_or_prefix]
            if len(exact) == 1:
                return _row_to_record(conn, exact[0])
            if len(rows) > 1:
                choices = ", ".join(str(r["run_id"])[:12] for r in rows[:5])
                raise LookupError(f"Ambiguous run prefix {run_id_or_prefix!r}: {choices}")
            return _row_to_record(conn, rows[0])

        active_sql = "SELECT * FROM runs WHERE state IN ('preparing', 'running', 'paused')"
        scoped_repo = repo_path or preferred_repo
        if not last and scoped_repo is not None:
            scoped = conn.execute(
                active_sql + " AND repo_path = ? ORDER BY updated_at DESC LIMIT 1",
                (str(scoped_repo.resolve()),),
            ).fetchone()
            if scoped is not None:
                return _row_to_record(conn, scoped)
        if not last and repo_path is None:
            any_active = conn.execute(active_sql + " ORDER BY updated_at DESC LIMIT 1").fetchone()
            if any_active is not None:
                return _row_to_record(conn, any_active)
        if last:
            if scoped_repo is not None:
                scoped_last = conn.execute(
                    "SELECT * FROM runs WHERE repo_path = ? "
                    "ORDER BY updated_at DESC, created_at DESC LIMIT 1",
                    (str(scoped_repo.resolve()),),
                ).fetchone()
                if scoped_last is not None:
                    return _row_to_record(conn, scoped_last)
            if repo_path is None:
                latest = conn.execute(
                    "SELECT * FROM runs ORDER BY updated_at DESC, created_at DESC LIMIT 1"
                ).fetchone()
                return _row_to_record(conn, latest) if latest is not None else None
        return None
    finally:
        conn.close()


def watch_run(
    state_dir: Path,
    renderer: EventRenderer,
    *,
    run_id: str | None = None,
    repo_path: Path | None = None,
    preferred_repo: Path | None = None,
    last: bool = False,
    wait: bool = True,
    follow: bool = True,
    dashboard: bool = False,
    poll_interval_s: float = 0.15,
) -> int:
    """Attach to a SpecRail run, replay existing events, and stream live updates."""
    console = (
        renderer.console if dashboard and not renderer.raw and os.getenv("TERM") != "dumb" else None
    )
    live = (
        Live(
            console=console,
            auto_refresh=False,
            transient=True,
            redirect_stdout=False,
            redirect_stderr=False,
        )
        if console
        else None
    )
    view = RunView()
    waiting_printed = False
    target: RunRecord | None = None
    try:
        while target is None:
            target = resolve_run(
                state_dir,
                run_id,
                repo_path=repo_path,
                preferred_repo=preferred_repo,
                last=last,
            )
            if target is not None:
                break
            if not wait or last:
                renderer.write_notice("No matching SpecRail run found.", tone="yellow")
                return 1
            if not waiting_printed:
                scope = f" for {repo_path}" if repo_path else ""
                renderer.write_notice(
                    f"Waiting for a SpecRail run to start{scope}… (Ctrl+C to exit)"
                )
                waiting_printed = True
            time.sleep(poll_interval_s)

        events_path = state_dir / "runs" / target.run_id / "events.jsonl"
        offset = 0
        last_kind = None
        paused_notice_shown = False
        terminal = {"succeeded": EventKind.RUN_SUCCEEDED, "stopped": EventKind.RUN_STOPPED}
        final_read = False
        while True:
            current = resolve_run(state_dir, target.run_id) or target
            state = current.state
            # Only advance past complete records, including across split UTF-8 writes.
            if events_path.exists():
                with events_path.open("rb") as handle:
                    handle.seek(offset)
                    for line in handle:
                        if not line.endswith(b"\n"):
                            break
                        offset += len(line)
                        try:
                            event = RunEvent.model_validate_json(line)
                        except ValueError:
                            continue
                        if not renderer.raw:
                            view.observe(event)
                        if not live and (renderer.raw or event.kind != EventKind.RUN_SUCCEEDED):
                            renderer.render(event)
                        last_kind = event.kind

            if state in terminal or (state == "paused" and not follow):
                if last_kind == terminal.get(state, EventKind.RUN_PAUSED) or final_read:
                    if live:
                        live.stop()
                    if live and console:
                        console.print(view.panel(current, console.width, console.height))
                    if last_kind is None:
                        renderer.write_notice(
                            f"Run {target.run_id[:8]} · {state.upper()} · {target.branch_name} · No events recorded."
                        )
                    elif state in terminal and not renderer.raw:
                        renderer.write_summary(view, current)
                    return 0
                # State is committed before the coordinator writes its final event.
                final_read = True
            else:
                final_read = False
            if live and console:
                if not live.is_started:
                    live.start()
                live.update(view.panel(current, console.width, console.height), refresh=True)
            elif state == "paused" and follow and not paused_notice_shown:
                renderer.write_notice(
                    f"Run {target.run_id[:8]} paused. Waiting for resume_plan, update_plan, or stop_plan… (Ctrl+C to detach)"
                )
                paused_notice_shown = True
            elif state != "paused":
                paused_notice_shown = False
            time.sleep(poll_interval_s)
    except (LookupError, sqlite3.Error, OSError) as exc:
        if live:
            live.stop()
        renderer.write_notice(str(exc), tone="red")
        return 1
    except KeyboardInterrupt:
        if live:
            live.stop()
        if not renderer.raw:
            renderer.write_line()
        renderer.write_notice("Detached from watch (any active run continues in the background).")
        return 0
    finally:
        if live:
            live.stop()
