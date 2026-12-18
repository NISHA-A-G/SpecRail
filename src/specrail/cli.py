"""Project configuration, environment checks, model qualification and schema export."""

import asyncio
import json
import os
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.table import Table
from rich.text import Text

from specrail.config import ProjectConfig, load_config
from specrail.events import (
    CallbackEventSink,
    EventSink,
)
from specrail.qualification import QUALIFY_STEP as QUALIFY_STEP
from specrail.qualification import RECOVERY_TEST as RECOVERY_TEST
from specrail.qualification import prepare_fixture_repo as prepare_fixture_repo
from specrail.qualification import qualification_config as qualification_config
from specrail.qualification import run_qualification
from specrail.render import EventRenderer, supports_color
from specrail.run_history import detect_git_root, list_runs
from specrail.schemas import Plan
from specrail.storage import default_state_dir
from specrail.watch import watch_run

app = typer.Typer(no_args_is_help=True)

ConfigOption = Annotated[
    Path | None,
    typer.Option("--config", "-c", help="Trusted project config (default: $SPECRAIL_CONFIG)"),
]


@app.callback()
def main() -> None:
    """SpecRail development and project setup."""


@app.command()
def export_schema(
    output: Annotated[Path, typer.Option("--output", "-o")] = Path(
        ".claude/skills/spec/plan_schema.json"
    ),
) -> None:
    """Generate the planner's JSON Schema from the shared contract."""
    schema = json.dumps(Plan.model_json_schema(), indent=2) + "\n"
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=output.parent, delete=False) as stream:
        tmp = Path(stream.name)
    try:
        with tmp.open("w", encoding="utf-8") as handle:
            handle.write(schema)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, output)
    finally:
        tmp.unlink(missing_ok=True)


# ---------------------------------------------------------------- init-config

_TEMPLATE = """project_name = {name}
repo_path = {repo}
allowed_source_roots = ["src/{package}"]
protected_test_roots = ["tests"]
protected_extra_paths = ["pyproject.toml", "pytest.ini", "conftest.py"]

[docker]
image = "specrail-{slug}-test:latest"
workdir = "/workspace"
python_import_paths = ["src"]
verify_import_module = "{package}"
container_user = "65534:65534"
test_timeout_s = 120

[inference]
base_url = "http://127.0.0.1:8080/v1"
model_id = "your-configured-model"
context_window = 32768
max_output_tokens = 4096
request_timeout_s = 300

[budgets]
max_failed_attempts = 3
step_active_budget_s = 900
"""


@app.command()
def init_config(
    repo: Annotated[Path, typer.Argument(help="Target repository checkout")],
    name: Annotated[str | None, typer.Option(help="Project name (default: folder name)")] = None,
    output: Annotated[Path | None, typer.Option("--output", "-o")] = None,
) -> None:
    """Scaffold a trusted project config outside the repository."""
    repo = repo.expanduser().resolve()
    if not (repo / ".git").exists():
        raise typer.BadParameter(f"{repo} is not a Git checkout")
    project = name or repo.name
    target = output or Path.home() / ".config/specrail/projects" / f"{project}.toml"
    target = target.expanduser().resolve()
    if target.is_relative_to(repo):
        raise typer.BadParameter("The config must live outside the repository")
    if target.exists():
        raise typer.BadParameter(f"{target} already exists; edit it instead")
    package = project.replace("-", "_")
    text = _TEMPLATE.format(
        name=json.dumps(project),
        repo=json.dumps(repo.as_posix()),
        package=package,
        slug=package.replace("_", "-").lower(),
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    if os.name == "posix":
        target.parent.chmod(0o700)
    print(f"Wrote {target}. Review source roots, image and endpoint, then run check-env.")


# ---------------------------------------------------------------- check-env


def _version(*cmd: str) -> str | None:
    if shutil.which(cmd[0]) is None:
        return None
    try:
        done = subprocess.run(cmd, capture_output=True, text=True, timeout=20, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return (done.stdout or done.stderr).strip().splitlines()[0] if done.returncode == 0 else None


async def _check_env(cfg: ProjectConfig) -> list[tuple[str, bool, str]]:
    from specrail.docker_runner import DockerRunner, InfrastructureError, snapshot_commit
    from specrail.inference import InferenceClient, InferenceError

    results: list[tuple[str, bool, str]] = []
    for label, cmd in (
        ("git", ("git", "--version")),
        ("ripgrep", ("rg", "--version")),
        ("docker", ("docker", "version", "--format", "{{.Server.Version}}")),
    ):
        found = _version(*cmd)
        results.append((label, found is not None, found or "not available"))
    image = _version("docker", "image", "inspect", "--format", "{{.Id}}", cfg.docker.image)
    results.append(("image", image is not None, image or f"{cfg.docker.image} not found locally"))

    if image is not None:
        snapshot = None
        step_label = "import location"
        try:
            snapshot = await snapshot_commit(cfg.repo_path, "HEAD", {})
            runner = DockerRunner(cfg.docker)
            located = await runner.check_import(snapshot, cfg.docker.verify_import_module)
            roots = [f"{cfg.docker.workdir}/{p}/" for p in cfg.docker.python_import_paths]
            ok = any(located.startswith(root) for root in roots)
            results.append((step_label, ok, located + ("" if ok else " (not the mounted source!)")))
            for check_cmd in cfg.docker.check_commands:
                step_label = f"check: {shlex.join(check_cmd)}"
                try:
                    res = await runner.run_check(snapshot, check_cmd)
                except InfrastructureError as exc:
                    results.append((step_label, False, str(exc)))
                    continue
                cmd_ok = res.returncode == 0 and not res.timed_out
                detail = (
                    "ok"
                    if cmd_ok
                    else (
                        "timed out"
                        if res.timed_out
                        else f"exit {res.returncode}: {(res.output.splitlines()[0] if res.output else 'failed')}"
                    )
                )
                results.append((step_label, cmd_ok, detail))
        except InfrastructureError as exc:
            results.append((step_label, False, str(exc)))
        finally:
            if snapshot is not None:
                shutil.rmtree(snapshot, ignore_errors=True)

    client = InferenceClient(cfg.inference)
    try:
        models = await client.list_models()
        listed = cfg.inference.model_id in models
        results.append(
            (
                "inference",
                True,
                f"{cfg.inference.base_url} serves {', '.join(models) or 'no models'}",
            )
        )
        results.append(
            ("model id", listed, cfg.inference.model_id + ("" if listed else " not listed"))
        )
    except InferenceError as exc:
        results.append(("inference", False, str(exc)))
    finally:
        await client.close()
    return results


@app.command()
def check_env(config: ConfigOption = None) -> None:
    """Check Git, ripgrep, Docker, the test image, its import location and the endpoint."""
    cfg = load_config(config)
    results = asyncio.run(_check_env(cfg))
    for label, ok, detail in results:
        print(f"{'ok  ' if ok else 'FAIL'}  {label:<16} {detail}")
    if not all(ok for _, ok, _ in results):
        raise typer.Exit(1)


# ---------------------------------------------------------------- qualify


@app.command()
def qualify(
    config: ConfigOption = None,
    fixture: Annotated[Path, typer.Option(help="Fixture to copy")] = Path("fixtures/orders_api"),
    output: Annotated[Path | None, typer.Option("--output", "-o", help="Write JSON report")] = None,
    budget_s: Annotated[float, typer.Option(help="Active-time budget in seconds")] = 900.0,
    notes: Annotated[
        str, typer.Option(help="Model file, quantization, runtime build, template, peak memory")
    ] = "",
    diffs: Annotated[bool, typer.Option("--diffs", help="Show inline diffs on edits")] = False,
    verbose: Annotated[
        bool, typer.Option("--verbose", "-v", help="Show failure tracebacks")
    ] = False,
    quiet: Annotated[
        bool, typer.Option("--quiet", "-q", help="Suppress live progress output on stderr")
    ] = False,
    no_color: Annotated[bool, typer.Option("--no-color", help="Disable ANSI colors")] = False,
) -> None:
    """Qualify the configured endpoint on a disposable copy of the Orders API fixture."""
    cfg = load_config(config)
    if not (fixture / "src/orders_api").is_dir():
        raise typer.BadParameter(f"{fixture} is not the Orders API fixture")
    sink: EventSink | None = None
    if not quiet:
        renderer = EventRenderer(
            sys.stderr,
            color=not no_color and supports_color(sys.stderr),
            diffs=diffs,
            verbose=verbose,
        )
        sink = CallbackEventSink(
            renderer.render,
            run_id="qualify",
            secrets=(cfg.inference.api_key.get_secret_value(),),
        )
    report = asyncio.run(
        run_qualification(cfg, fixture.resolve(), budget_s, notes, event_sink=sink)
    )
    text = json.dumps(report, indent=2, default=str)
    if output:
        output.write_text(text + "\n", encoding="utf-8")
    summary = {
        k: report.get(k)
        for k in (
            "model_id",
            "passed",
            "usage",
            "attempts",
            "changed_files",
            "recovery_exercised",
            "protections",
            "elapsed_s",
            "failure",
        )
    }
    print(json.dumps(summary, indent=2, default=str))
    if not report["passed"]:
        raise typer.Exit(1)


# ---------------------------------------------------------------- watch & runs


@app.command()
def watch(
    run_id: Annotated[
        str | None, typer.Argument(help="Run ID or prefix (auto-detects active run)")
    ] = None,
    config: ConfigOption = None,
    last: Annotated[
        bool, typer.Option("--last", help="Watch or replay the most recent run")
    ] = False,
    wait: Annotated[
        bool,
        typer.Option("--wait/--no-wait", help="Wait for a run to start if none is active"),
    ] = True,
    follow: Annotated[
        bool,
        typer.Option("--follow/--no-follow", help="Keep watching across pauses until stopped/done"),
    ] = True,
    diffs: Annotated[
        bool, typer.Option("--diffs", help="Show inline unified diffs on file edits")
    ] = False,
    verbose: Annotated[
        bool, typer.Option("--verbose", "-v", help="Show full test failure tracebacks")
    ] = False,
    dashboard: Annotated[
        bool,
        typer.Option(
            "--dashboard",
            "-d",
            help="Show a live terminal dashboard. Redirected output uses the scrolling log.",
        ),
    ] = False,
    raw: Annotated[bool, typer.Option("--raw", help="Print raw JSONL events")] = False,
    no_color: Annotated[bool, typer.Option("--no-color", help="Disable ANSI colors")] = False,
) -> None:
    """Watch live progress, tool calls, edited files and test results for a SpecRail run."""
    if dashboard and (diffs or verbose or raw):
        raise typer.BadParameter("--dashboard cannot be combined with --diffs, --verbose or --raw")
    repo_path = load_config(config).repo_path if config is not None else None
    preferred = None if repo_path is not None else detect_git_root()
    renderer = EventRenderer(
        sys.stdout,
        color=not no_color and supports_color(sys.stdout),
        diffs=diffs,
        verbose=verbose,
        raw=raw,
    )
    code = watch_run(
        default_state_dir(),
        renderer,
        run_id=run_id,
        repo_path=repo_path,
        preferred_repo=preferred,
        last=last,
        wait=wait,
        follow=follow,
        dashboard=dashboard,
    )
    if code != 0:
        raise typer.Exit(code)


@app.command()
def runs(
    config: ConfigOption = None,
    limit: Annotated[int, typer.Option("--limit", "-n", min=1, max=100)] = 20,
) -> None:
    """List recent SpecRail runs from local state."""
    repo_path = load_config(config).repo_path if config is not None else None
    try:
        records = list_runs(default_state_dir(), repo_path=repo_path, limit=limit)
    except sqlite3.Error as exc:
        typer.echo(f"Cannot read run history. {exc}", err=True)
        raise typer.Exit(1) from exc
    if not records:
        print("No SpecRail runs recorded yet.")
        return
    console = Console(
        highlight=False, markup=False, color_system="auto" if supports_color(sys.stdout) else None
    )
    table = Table(box=None, padding=(0, 1), pad_edge=False, show_edge=False)
    columns = ["RUN ID", "STATE", "STEP", "REPO"]
    if console.width >= 58:
        columns.append("UPDATED")
    if console.width >= 82:
        columns.append("BRANCH")
    for name in columns:
        table.add_column(name, no_wrap=True, ratio=1 if name in ("REPO", "BRANCH") else None)
    for rec in records:
        step = (
            f"{min(rec.active_step_index + 1, rec.total_steps)}/{rec.total_steps}"
            if rec.total_steps
            else "-"
        )
        row = [rec.run_id[:8], rec.state, step, rec.repo_path.name]
        if "UPDATED" in columns:
            row.append(
                datetime.fromisoformat(rec.updated_at).astimezone().strftime("%Y-%m-%d %H:%M")
            )
        if "BRANCH" in columns:
            row.append(rec.branch_name)
        table.add_row(*(Text(value) for value in row))
    console.print(table)
