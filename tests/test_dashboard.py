"""Live terminal, replay, and committed diff coverage."""

import io
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest
from rich.console import Console
from typer.testing import CliRunner

from specrail.cli import app
from specrail.dashboard import RunView, committed_changes
from specrail.events import EventKind, JsonlEventSink
from specrail.watch import EventRenderer, RunRecord, watch_run


def record(repo: Path) -> RunRecord:
    return RunRecord(
        run_id="abc12345",
        repo_path=repo,
        branch_name="specrail/demo",
        state="running",
        active_step_index=1,
        total_steps=2,
        steps=("list", "export"),
        base_commit="a" * 40,
        current_commit="b" * 40,
        pause_reason=None,
        created_at="2026-12-16T10:00:00+00:00",
        updated_at="2026-12-16T10:01:02+00:00",
    )


def test_net_committed_changes(tmp_path: Path) -> None:
    def git(*args: str) -> str:
        return subprocess.check_output(
            [
                "git",
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.org",
                "-c",
                "commit.gpgsign=false",
                *args,
            ],
            cwd=tmp_path,
            text=True,
        ).strip()

    git("init", "-q")
    source = tmp_path / "demo file.py"

    def commit(content: str) -> str:
        source.write_text(content)
        git("add", ".")
        git("commit", "-qm", "test")
        return git("rev-parse", "HEAD")

    base = commit("old\n")
    commit("middle\n")
    final = commit("new\nextra\n")
    source.write_text("uncommitted")
    run = replace(record(tmp_path), base_commit=base, current_commit=final)
    assert committed_changes(run) == ["Committed files  1   +2 -1", "  demo file.py"]
    assert committed_changes(replace(run, repo_path=tmp_path / "missing")) == []


@pytest.mark.parametrize("width", [40, 80, 120])
def test_live_to_summary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, width: int) -> None:
    run = record(tmp_path)
    sink = JsonlEventSink(tmp_path / "runs" / run.run_id / "events.jsonl", run_id=run.run_id)
    sink.emit(EventKind.RUN_STARTED, model_id="demo-model", goal="Filter orders")
    sink.emit(EventKind.LLM_WAITING, estimated_tokens=10, context_limit=100, turn=1)
    sink.emit(EventKind.LLM_RESPONDED, prompt_tokens=12, completion_tokens=8, turn=1, tool_calls=1)
    sink.emit(EventKind.TEST_SUMMARY, stage="focused", passed=2, collected=2)
    sink.emit(EventKind.TEST_SUMMARY, stage="regression", passed=12, collected=12)
    states = iter([run, run, replace(run, state="succeeded", active_step_index=2)])
    monkeypatch.setattr("specrail.watch.resolve_run", lambda *args, **kwargs: next(states))
    monkeypatch.setattr("specrail.watch.time.sleep", lambda _: sink.emit(EventKind.RUN_SUCCEEDED))
    monkeypatch.setenv("TERM", "xterm")
    out = io.StringIO()
    renderer = EventRenderer(out, color=False)
    renderer.console = Console(
        file=out, width=width, height=22, force_terminal=True, color_system=None
    )
    assert watch_run(tmp_path, renderer, dashboard=True) == 0
    text = out.getvalue()
    assert "1/2 committed" in text and "2/2 committed" in text
    assert "demo-model" in text and "Worker activity" in text
    assert "Last regression  12/12 passed" in text and "Reported tokens  20" in text
    assert "01:02 elapsed" in text and "git diff aaaaaaaa..bbbbbbbb" in text
    assert "\x1b[?25h" in text


def test_paused_panel_and_cli_modes(tmp_path: Path) -> None:
    run = replace(record(tmp_path), state="paused", pause_reason="agent_blocked")
    buf = io.StringIO()
    Console(file=buf, width=40).print(RunView().panel(run, 40, 12))
    assert "agent_blocked" in buf.getvalue()
    for flag in ("--raw", "--verbose", "--diffs"):
        assert CliRunner().invoke(app, ["watch", "--dashboard", flag]).exit_code == 2
