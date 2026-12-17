"""Exercise a configured model on an isolated Orders API fixture."""

import json
import os
import platform
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from specrail.config import ProjectConfig
from specrail.events import (
    EventKind,
    EventSink,
    NullEventSink,
    bind_event_sink,
    bind_step_id,
    summarize_report,
)
from specrail.schemas import NewTestModule, Step, WriteOperation, WritePermission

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


async def run_qualification(
    cfg: ProjectConfig,
    fixture: Path,
    budget_s: float,
    notes: str,
    *,
    event_sink: EventSink | None = None,
) -> dict[str, Any]:
    from specrail.agent import Agent, LocalStepControl
    from specrail.docker_runner import DockerRunner, snapshot_worktree
    from specrail.inference import InferenceClient
    from specrail.verifier import Verifier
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
