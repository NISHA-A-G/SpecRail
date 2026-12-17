"""Follow or replay a run, managing terminal lifecycle and pause handling."""

from __future__ import annotations

import os
import sqlite3
import time
from pathlib import Path

from rich.live import Live

from specrail.dashboard import RunView
from specrail.events import EventKind, RunEvent
from specrail.render import EventRenderer as EventRenderer
from specrail.render import supports_color as supports_color
from specrail.run_history import RunRecord as RunRecord
from specrail.run_history import detect_git_root as detect_git_root
from specrail.run_history import list_runs as list_runs
from specrail.run_history import resolve_run as resolve_run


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
