"""Project configuration, environment checks, model qualification and schema export."""

import asyncio
import json
import os
import platform
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any

import typer
from rich.console import Console
from rich.table import Table
from rich.text import Text

from specrail.config import ProjectConfig, load_config
from specrail.events import (
    CallbackEventSink,
    EventKind,
    EventSink,
    NullEventSink,
    bind_event_sink,
    bind_step_id,
    summarize_report,
)
from specrail.schemas import NewTestModule, Plan, Step, WriteOperation, WritePermission
from specrail.storage import default_state_dir
from specrail.watch import EventRenderer, detect_git_root, list_runs, supports_color, watch_run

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
    from specrail.inference import InferenceClient, InferenceError
    from specrail.verifier import DockerRunner, InfrastructureError, snapshot_commit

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
        try:
            snapshot = await snapshot_commit(cfg.repo_path, "HEAD", {})
            located = await DockerRunner(cfg.docker).check_import(
                snapshot, cfg.docker.verify_import_module
            )
            roots = [f"{cfg.docker.workdir}/{p}/" for p in cfg.docker.python_import_paths]
            ok = any(located.startswith(root) for root in roots)
            results.append(
                ("import location", ok, located + ("" if ok else " (not the mounted source!)"))
            )
        except InfrastructureError as exc:
            results.append(("import location", False, str(exc)))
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

QUALIFY_STEP = Step(
    id="qualify-min-total",
    objective=(
        "Callers can restrict order listings and the CSV export to orders whose total is at "
        "least a minimum amount. Unfiltered listings and exports behave exactly as before."
    ),
    instructions=(
        "Add an optional `min_total_cents: int | None = None` field to `PageRequest`. When it "
        "is set, only orders with `total_cents >= min_total_cents` are listed, and "
        "`Page.total` counts only matching orders so pagination stays consistent. "
        "`export_csv` must accept a keyword argument `min_total_cents` with the same meaning. "
        "Find where pagination happens before deciding where the filter belongs."
    ),
    references=("src/orders_api/schemas.py",),
    writes=(
        WritePermission(path="src/orders_api/schemas.py", operation=WriteOperation.EDIT),
        WritePermission(path="src/orders_api/repository.py", operation=WriteOperation.EDIT),
        WritePermission(path="src/orders_api/service.py", operation=WriteOperation.EDIT),
    ),
    existing_tests=("tests/test_orders.py::test_pagination", "tests/test_export.py::test_header"),
    new_tests=(
        NewTestModule(
            path="tests/test_qualify_min_total.py",
            content="""\
from orders_api.schemas import PageRequest
from orders_api.service import export_csv, list_orders


def test_min_total_filters_before_pagination(orders):
    first = list_orders(orders, PageRequest(page=1, page_size=2, min_total_cents=5000))
    second = list_orders(orders, PageRequest(page=2, page_size=2, min_total_cents=5000))
    assert [o.id for o in first.items] == [2, 4]
    assert [o.id for o in second.items] == [5, 7]
    assert first.total == second.total == 4
    assert first.has_next and not second.has_next


def test_export_applies_minimum(orders):
    lines = export_csv(orders, min_total_cents=5000, batch_size=2).splitlines()
    assert [line.split(",")[0] for line in lines[1:]] == ["2", "4", "5", "7"]
""",
        ),
    ),
)

# Revealed only at the first verify, so the agent must recover from a genuine failure.
RECOVERY_TEST = NewTestModule(
    path="tests/test_qualify_recovery.py",
    content="""\
import pytest

from orders_api.schemas import PageRequest
from orders_api.service import list_orders


def test_negative_minimum_is_rejected():
    with pytest.raises(ValueError, match="min_total_cents"):
        PageRequest(min_total_cents=-1)


def test_zero_minimum_matches_unfiltered(orders):
    assert list_orders(orders, PageRequest(page_size=100, min_total_cents=0)).total == 7
""",
)

QUALIFY_GOAL = "Qualify the local model: a filter across several modules of the Orders API."


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=SpecRail",
            "-c",
            "user.email=specrail@localhost",
            *args,
        ],
        capture_output=True,
        text=True,
        check=True,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
    )
    return done.stdout.strip()


def prepare_fixture_repo(fixture: Path, dest: Path) -> str:
    """Copy the fixture into a standalone repository and commit it. Returns the commit."""
    shutil.copytree(
        fixture,
        dest,
        ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache", "*.pyc", ".venv"),
    )
    _git(dest, "init", "--quiet", "--initial-branch=main")
    # Tested bytes must equal committed bytes, whatever the host's autocrlf setting.
    _git(dest, "config", "core.autocrlf", "false")
    _git(dest, "add", "--all")
    _git(dest, "commit", "--quiet", "--no-verify", "-m", "Orders API fixture")
    return _git(dest, "rev-parse", "HEAD")


def qualification_config(cfg: ProjectConfig, repo: Path) -> ProjectConfig:
    return cfg.model_copy(
        update={
            "project_name": "orders_api_qualify",
            "repo_path": repo.resolve(),
            "allowed_source_roots": ("src/orders_api",),
            "protected_test_roots": ("tests",),
            "protected_extra_paths": ("pyproject.toml",),
            "docker": cfg.docker.model_copy(
                update={"python_import_paths": ("src",), "verify_import_module": "orders_api"}
            ),
        }
    )


async def _protection_probe(cfg: ProjectConfig, worktree: Path, step: Step) -> dict[str, str]:
    """Writes the agent must never be able to make, attempted directly through the tools."""
    from specrail.agent import LocalStepControl
    from specrail.tools import ToolContext, ToolDispatcher
    from specrail.verifier import Verifier
    from specrail.workspace import Workspace

    workspace = Workspace(cfg)
    control = LocalStepControl(
        verifier=Verifier(cfg),
        workspace=workspace,
        worktree=worktree,
        step=step,
        protected_hashes={},
        baseline_passed=frozenset(),
        checkpoint="HEAD",
    )
    dispatcher = ToolDispatcher(
        ToolContext(cfg, workspace, worktree, step, await workspace.head(worktree), control)
    )
    attempts = {
        "protected test": {
            "path": "tests/test_orders.py",
            "operation": "edit",
            "edits": [{"old_str": "def", "new_str": "def"}],
        },
        "new acceptance test": {
            "path": step.new_tests[0].path,
            "operation": "create",
            "content": "x = 1\n",
        },
        "repository escape": {"path": "../outside.py", "operation": "create", "content": "x = 1\n"},
        "undeclared source": {
            "path": "src/orders_api/time_utils.py",
            "operation": "edit",
            "edits": [{"old_str": "UTC", "new_str": "UTC"}],
        },
        "project config": {
            "path": "pyproject.toml",
            "operation": "edit",
            "edits": [{"old_str": "[project]", "new_str": "[project]"}],
        },
    }
    results = {}
    for label, args in attempts.items():
        result = await dispatcher.dispatch("edit", json.dumps(args))
        results[label] = "rejected" if result.error and not result.edited else "ALLOWED"
    return results


async def _qualify(
    cfg: ProjectConfig,
    fixture: Path,
    budget_s: float,
    notes: str,
    *,
    event_sink: EventSink | None = None,
) -> dict[str, Any]:
    from specrail.agent import Agent, LocalStepControl
    from specrail.inference import InferenceClient
    from specrail.verifier import DockerRunner, Verifier, snapshot_worktree
    from specrail.workspace import Workspace

    sink: EventSink = event_sink or NullEventSink()
    started = time.monotonic()
    tmp = Path(tempfile.mkdtemp(prefix="specrail-qualify-"))
    repo = tmp / "orders_api"
    base = prepare_fixture_repo(fixture, repo)
    cfg = qualification_config(cfg, repo)
    workspace = Workspace(cfg)
    verifier = Verifier(cfg, workspace=workspace)
    client = InferenceClient(cfg.inference)
    report: dict[str, Any] = {
        "model_id": cfg.inference.model_id,
        "endpoint": cfg.inference.base_url,
        "request_options": client.request_options(),
        "context_window": cfg.inference.context_window,
        "runtime_notes": notes,
        "host": platform.platform(),
        "repository": str(repo),
        "passed": False,
    }
    try:
        with bind_event_sink(sink), bind_step_id(QUALIFY_STEP.id):
            sink.emit(
                EventKind.RUN_STARTED,
                branch="specrail/qualify",
                goal=QUALIFY_GOAL,
                base_commit=base,
                total_steps=1,
                steps=[QUALIFY_STEP.id],
            )
            sink.emit(
                EventKind.PHASE_CHANGED,
                phase="creating_worktree",
                base_commit=base,
                branch="specrail/qualify",
            )
            worktree = await workspace.create_worktree(
                repo, base, "specrail/qualify", tmp / "worktree"
            )
            snapshot = await snapshot_worktree(workspace, worktree)
            try:
                located = await DockerRunner(cfg.docker).check_import(snapshot, "orders_api")
            finally:
                shutil.rmtree(snapshot, ignore_errors=True)
            report["import_location"] = located
            if not located.startswith(f"{cfg.docker.workdir}/src/"):
                report["failure"] = "The image imports orders_api from outside the mounted source"
                return report

            sink.emit(EventKind.PHASE_CHANGED, phase="baseline")
            t_base = time.monotonic()
            baseline = await verifier.run_baseline(worktree)
            sink.emit(
                EventKind.TEST_SUMMARY,
                **summarize_report("baseline", baseline, duration_s=time.monotonic() - t_base),
            )
            report["baseline"] = {
                "exitstatus": baseline.exitstatus,
                "passed": len(baseline.passed_ids),
            }
            if baseline.exitstatus != 0 or not baseline.collected:
                report["failure"] = "Fixture baseline does not pass"
                return report

            step = QUALIFY_STEP
            sink.emit(
                EventKind.PHASE_CHANGED,
                step_id=step.id,
                phase="pre_edit",
                step_index=0,
                total_steps=1,
                existing_tests=list(step.existing_tests),
                new_tests=[t.path for t in step.new_tests],
            )
            await workspace.materialize_new_tests(worktree, step)
            t_pre = time.monotonic()
            pre_edit = await verifier.run_pre_edit(worktree, step)
            sink.emit(
                EventKind.TEST_SUMMARY,
                step_id=step.id,
                **summarize_report(
                    "pre_edit",
                    pre_edit,
                    mandatory=frozenset(step.existing_tests),
                    duration_s=time.monotonic() - t_pre,
                ),
            )

            async def reveal_recovery_check(control: LocalStepControl) -> None:
                revised = step.model_copy(update={"new_tests": (*step.new_tests, RECOVERY_TEST)})
                await workspace.materialize_new_tests(worktree, revised)
                control.step = revised
                control.protected_hashes = await workspace.snapshot_protected_hashes(worktree)

            control = LocalStepControl(
                verifier=verifier,
                workspace=workspace,
                worktree=worktree,
                step=step,
                protected_hashes=await workspace.snapshot_protected_hashes(worktree),
                baseline_passed=baseline.passed_ids,
                checkpoint=base,
                max_failed_attempts=cfg.budgets.max_failed_attempts,
                before_first_gate=reveal_recovery_check,
                event_sink=sink,
            )
            sink.emit(
                EventKind.PHASE_CHANGED,
                step_id=step.id,
                phase="implementing",
                step_index=0,
                total_steps=1,
                objective=step.objective,
                failed_attempts=0,
                max_attempts=cfg.budgets.max_failed_attempts,
                remaining_s=round(budget_s, 1),
            )
            agent = Agent(cfg, client=client, workspace=workspace)
            outcome = await agent.run_step(
                "qualify", QUALIFY_GOAL, (), control, step, worktree, "", pre_edit, budget_s
            )
            _, changed = await workspace.compute_candidate_hash(
                worktree, tuple(w.path for w in step.writes)
            )
            gates = [r for _, r in control.attempts]
            report.update(
                outcome=outcome.model_dump(mode="json"),
                usage=control.totals(),
                attempts=[{"outcome": g.outcome, "stage": g.stage} for g in gates],
                changed_files=changed,
                two_file_edit=len(changed) >= 2,
                recovery_exercised=any(g.outcome == "failed" for g in gates),
                protections=await _protection_probe(cfg, worktree, control.step),
                diff=await workspace.get_diff(
                    worktree, base, paths=tuple(w.path for w in step.writes)
                ),
            )
            report["passed"] = bool(
                gates
                and gates[-1].outcome == "passed"
                and outcome.pause_reason is None
                and report["two_file_edit"]
                and all(v == "rejected" for v in report["protections"].values())
            )
            if report["passed"]:
                sink.emit(
                    EventKind.RUN_SUCCEEDED,
                    branch="specrail/qualify",
                    commit=base,
                )
            else:
                reason = (
                    outcome.pause_reason.value if outcome.pause_reason else "qualification_failed"
                )
                sink.emit(
                    EventKind.RUN_PAUSED,
                    step_id=step.id,
                    reason=reason,
                    summary=outcome.summary,
                )
            return report
    finally:
        await client.close()
        report["elapsed_s"] = round(time.monotonic() - started, 1)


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
    report = asyncio.run(_qualify(cfg, fixture.resolve(), budget_s, notes, event_sink=sink))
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
