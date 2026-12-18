"""Workspace, reporter and gate tests. Docker is replaced by a host pytest runner.

The real container path is exercised only when SPECRAIL_DOCKER_TESTS=1 and the fixture
image is built (``docker build -t specrail-orders-api-test:latest fixtures/orders_api``).
"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

import pytest

from specrail.cli import QUALIFY_STEP, prepare_fixture_repo
from specrail.config import DockerConfig, InferenceConfig, ProjectConfig
from specrail.docker_runner import CheckResult
from specrail.schemas import NewTestModule, PauseReason, Step
from specrail.verifier import (
    DockerRunner,
    RunnerResult,
    Verifier,
    parse_report,
    pre_edit_problems,
    pytest_args,
    snapshot_worktree,
)
from specrail.workspace import Workspace, WorkspaceError, run_git

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "orders_api"
REPORTER = ROOT / "src" / "specrail" / "_harness_reporter.py"


# ---------------------------------------------------------------- shared helpers


def make_config(repo: Path, **docker: object) -> ProjectConfig:
    return ProjectConfig(
        project_name="orders_api",
        repo_path=repo,
        allowed_source_roots=("src/orders_api",),
        protected_test_roots=("tests",),
        protected_extra_paths=("pyproject.toml",),
        docker=DockerConfig.model_validate(
            {
                "image": "specrail-orders-api-test:latest",
                "python_import_paths": ("src",),
                "verify_import_module": "orders_api",
                **docker,
            }
        ),
        inference=InferenceConfig(
            base_url="http://127.0.0.1:9/v1", model_id="fake-model", context_window=32768
        ),
    )


def fixture_repo(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "orders_api"
    return repo, prepare_fixture_repo(FIXTURE, repo)


class HostRunner:
    """Test double for DockerRunner: the same arguments and reporter, on the host."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    async def run(self, snapshot: Path, nodeids: Sequence[str]) -> RunnerResult:
        self.calls.append(list(nodeids))
        plugin = snapshot.parent / f"{snapshot.name}-plugin"
        plugin.mkdir(exist_ok=True)
        shutil.copyfile(REPORTER, plugin / "_harness_reporter.py")
        env = {
            **os.environ,
            "PYTHONPATH": os.pathsep.join([str(plugin), str(snapshot / "src")]),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        env.pop("PYTEST_ADDOPTS", None)
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "no:asyncio",
            *pytest_args(nodeids),
            cwd=snapshot,
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        out, _ = await proc.communicate()
        shutil.rmtree(plugin, ignore_errors=True)
        text = out.decode(errors="replace")
        return RunnerResult(parse_report(text), proc.returncode or 0, False, text[-4000:])

    async def kill(self) -> None:
        return None

    async def run_check(self, snapshot: Path, argv: Sequence[str]) -> CheckResult:
        self.calls.append(list(argv))
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=snapshot,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        out, _ = await proc.communicate()
        return CheckResult(
            argv=tuple(argv),
            returncode=proc.returncode or 0,
            timed_out=False,
            output=out.decode(errors="replace").strip(),
        )


async def make_worktree(
    tmp_path: Path, **docker: object
) -> tuple[ProjectConfig, Workspace, Path, str]:
    repo, base = fixture_repo(tmp_path)
    cfg = make_config(repo, **docker)
    workspace = Workspace(cfg)
    worktree = await workspace.create_worktree(repo, base, "specrail/test", tmp_path / "wt")
    return cfg, workspace, worktree, base


def write(worktree: Path, rel: str, old: str, new: str) -> None:
    path = worktree / rel
    text = path.read_bytes().decode()
    assert text.count(old) == 1, old
    path.write_bytes(text.replace(old, new).encode())


MIN_TOTAL_IMPLEMENTATION = {
    "src/orders_api/schemas.py": [
        (
            "    page_size: int = 20\n",
            "    page_size: int = 20\n    min_total_cents: int | None = None\n",
        ),
    ],
    "src/orders_api/repository.py": [
        (
            "    def count(self) -> int:\n        return len(self._orders)\n",
            "    def _matching(self, minimum: int | None) -> list[Order]:\n"
            "        orders = self._ordered()\n"
            "        return orders if minimum is None else [o for o in orders if o.total_cents >= minimum]\n\n"
            "    def count(self, minimum: int | None = None) -> int:\n"
            "        return len(self._matching(minimum))\n",
        ),
        (
            "    def fetch_page(self, offset: int, limit: int) -> list[Order]:",
            "    def fetch_page(self, offset: int, limit: int, minimum: int | None = None) -> list[Order]:",
        ),
        ("return self._ordered()[offset", "return self._matching(minimum)[offset"),
    ],
    "src/orders_api/service.py": [
        ("request.page_size)\n", "request.page_size, request.min_total_cents)\n"),
        ("total=repository.count(),", "total=repository.count(request.min_total_cents),"),
        (
            "*, batch_size: int = EXPORT_BATCH_SIZE) -> str:",
            "*, batch_size: int = EXPORT_BATCH_SIZE, min_total_cents: int | None = None) -> str:",
        ),
        (
            "PageRequest(page=page_number, page_size=batch_size)",
            "PageRequest(page=page_number, page_size=batch_size, min_total_cents=min_total_cents)",
        ),
    ],
}


def implement_min_total(worktree: Path) -> None:
    for rel, edits in MIN_TOTAL_IMPLEMENTATION.items():
        for old, new in edits:
            write(worktree, rel, old, new)


# ---------------------------------------------------------------- reporter


def test_reporter_records_every_phase_and_collection_error(tmp_path: Path) -> None:
    suite = tmp_path / "suite"
    (suite / "tests").mkdir(parents=True)
    (suite / "tests" / "test_mix.py").write_text(
        "import pytest\n\n"
        "def test_ok():\n    pass\n\n"
        "def test_bad():\n    assert 1 == 2\n\n"
        "@pytest.mark.skip(reason='later')\ndef test_skip():\n    pass\n\n"
        "@pytest.mark.xfail(reason='known')\ndef test_xfail():\n    assert False\n\n"
        "@pytest.fixture\ndef broken():\n    yield\n    raise RuntimeError('teardown')\n\n"
        "def test_teardown(broken):\n    pass\n"
    )
    (suite / "tests" / "test_broken.py").write_text("from nowhere import thing\n")
    result = asyncio.run(HostRunner().run(suite, []))
    report = result.report
    assert report is not None
    assert report.exitstatus == 1
    assert [e.nodeid for e in report.collect_errors] == ["tests/test_broken.py"]
    assert report.passed_ids == {"tests/test_mix.py::test_ok"}
    outcomes = report.outcomes
    assert outcomes["tests/test_mix.py::test_bad"].phases["call"].outcome == "failed"
    assert "assert 1 == 2" in outcomes["tests/test_mix.py::test_bad"].phases["call"].longrepr
    assert outcomes["tests/test_mix.py::test_skip"].phases["setup"].outcome == "skipped"
    assert outcomes["tests/test_mix.py::test_xfail"].phases["call"].wasxfail == "known"
    assert outcomes["tests/test_mix.py::test_teardown"].phases["teardown"].outcome == "failed"


def test_fixture_baseline_passes(tmp_path: Path) -> None:
    async def scenario() -> None:
        cfg, workspace, worktree, _ = await make_worktree(tmp_path)
        report = await Verifier(cfg, runner=HostRunner(), workspace=workspace).run_baseline(
            worktree
        )
        assert report.exitstatus == 0
        assert not report.collect_errors
        assert len(report.passed_ids) == len(report.collected) >= 15

    asyncio.run(scenario())


def test_parse_report_ignores_noise() -> None:
    assert parse_report("garbage\n__SPECRAIL_PYTEST_REPORT__:{not json") is None
    assert parse_report("no sentinel") is None


def test_runner_crash_becomes_failing_report() -> None:
    report = RunnerResult(None, 137, False, "Killed").as_report()
    assert report.exitstatus == 137
    assert report.collect_errors and "Killed" in report.collect_errors[0].longrepr


# ---------------------------------------------------------------- docker command


def test_docker_command_is_locked_down(tmp_path: Path) -> None:
    runner = DockerRunner(make_config(tmp_path).docker)
    cmd = runner.command(tmp_path / "snap", "specrail-verify-x", ["python", "-m", "pytest"])
    joined = " ".join(cmd)
    for flag in (
        "--rm",
        "--network=none",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges:true",
        "--memory-swap=2g",
        "--pids-limit=256",
        "--user 65534:65534",
        f"{tmp_path / 'snap'}:/workspace:ro",
        "PYTHONPATH=/harness_plugin:/workspace/src",
    ):
        assert flag in joined
    assert ":/harness_plugin:ro" in joined
    assert "docker.sock" not in joined
    with pytest.raises(ValueError):
        pytest_args(["--rootdir=/"])


# ---------------------------------------------------------------- workspace


def test_worktree_lifecycle_and_commit(tmp_path: Path) -> None:
    async def scenario() -> None:
        cfg, workspace, worktree, base = await make_worktree(tmp_path)
        repo = cfg.repo_path
        assert await workspace.verify_clean_checkout(repo) == []
        step = QUALIFY_STEP
        hashes = await workspace.materialize_new_tests(worktree, step)
        assert set(hashes) == {"tests/test_qualify_min_total.py"}
        protected = await workspace.snapshot_protected_hashes(worktree)
        assert "tests/test_orders.py" in protected and "pyproject.toml" in protected
        writes = tuple(w.path for w in step.writes)

        empty, changed = await workspace.compute_candidate_hash(worktree, writes)
        assert changed == []
        implement_min_total(worktree)
        first, changed = await workspace.compute_candidate_hash(worktree, writes)
        assert changed == sorted(writes)
        assert first != empty
        assert (await workspace.compute_candidate_hash(worktree, writes))[0] == first
        diff = await workspace.get_diff(worktree, base, paths=writes)
        assert "+    min_total_cents: int | None = None" in diff
        assert "test_qualify" not in diff

        paths = [*changed, *hashes]
        tree = await workspace.stage_and_write_tree(worktree, paths)
        staged = await workspace.staged_file_hashes(worktree, paths)
        assert (
            staged["tests/test_qualify_min_total.py"] == hashes["tests/test_qualify_min_total.py"]
        )
        commit = await workspace.commit_staged(worktree, "specrail(qualify): min total")
        assert await workspace.inspect_head_tree_and_parent(worktree) == (commit, tree, base)
        assert await workspace.changed_paths(worktree) == []
        # The developer checkout never moves.
        assert (await run_git(repo, "rev-parse", "HEAD")).strip() == base
        assert await workspace.verify_clean_checkout(repo) == []

        (worktree / "src/orders_api/service.py").write_text("broken\n")
        await workspace.reset_to_commit(worktree, commit)
        assert await workspace.changed_paths(worktree) == []
        await workspace.remove_worktree(repo, worktree)
        assert not worktree.exists()
        branches = await run_git(repo, "branch", "--list", "specrail/test")
        assert "specrail/test" in branches

    asyncio.run(scenario())


def test_workspace_refuses_unsafe_operations(tmp_path: Path) -> None:
    async def scenario() -> None:
        cfg, workspace, worktree, base = await make_worktree(tmp_path)
        clobber = QUALIFY_STEP.model_copy(
            update={"new_tests": (NewTestModule(path="tests/test_orders.py", content="x = 1\n"),)}
        )
        with pytest.raises(WorkspaceError, match="tracked"):
            await workspace.materialize_new_tests(worktree, clobber)
        with pytest.raises(WorkspaceError, match="not empty"):
            await workspace.create_worktree(cfg.repo_path, base, "specrail/other", worktree)
        (cfg.repo_path / "dirty.txt").write_text("uncommitted")
        assert await workspace.verify_clean_checkout(cfg.repo_path) == ["dirty.txt"]
        # Anything staged earlier is dropped: only the named paths reach the tree.
        (worktree / "README.md").write_text("changed")
        await run_git(worktree, "add", "README.md")
        write(
            worktree,
            "src/orders_api/service.py",
            "EXPORT_BATCH_SIZE = 50",
            "EXPORT_BATCH_SIZE = 40",
        )
        await workspace.stage_and_write_tree(worktree, ["src/orders_api/service.py"])
        staged = await run_git(worktree, "diff", "--cached", "--name-only")
        assert staged.split() == ["src/orders_api/service.py"]
        with pytest.raises(WorkspaceError, match=r"clean relative"):
            await workspace.stage_and_write_tree(worktree, ["../outside.py"])

    asyncio.run(scenario())


# ---------------------------------------------------------------- gate


async def gate_setup(
    tmp_path: Path, step: Step = QUALIFY_STEP
) -> tuple[Verifier, Workspace, Path, str, dict[str, str], frozenset[str], HostRunner]:
    cfg, workspace, worktree, base = await make_worktree(tmp_path)
    runner = HostRunner()
    verifier = Verifier(cfg, runner=runner, workspace=workspace)
    baseline = await verifier.run_baseline(worktree)
    await workspace.materialize_new_tests(worktree, step)
    hashes = await workspace.snapshot_protected_hashes(worktree)
    return verifier, workspace, worktree, base, hashes, baseline.passed_ids, runner


def test_pre_edit_allows_missing_interface_only(tmp_path: Path) -> None:
    async def scenario() -> None:
        verifier, _, worktree, *_ = await gate_setup(tmp_path)
        report = await verifier.run_pre_edit(worktree, QUALIFY_STEP)
        assert (
            "tests/test_qualify_min_total.py::test_min_total_filters_before_pagination"
            in report.collected
        )
        assert report.exitstatus != 0
        assert pre_edit_problems(report, QUALIFY_STEP, ["orders_api"]) == []
        broken = QUALIFY_STEP.model_copy(
            update={"existing_tests": ("tests/test_orders.py::test_missing",)}
        )
        problems = pre_edit_problems(
            await verifier.run_pre_edit(worktree, broken), broken, ["orders_api"]
        )
        assert any("test_missing" in p for p in problems)

    asyncio.run(scenario())


def test_gate_passes_complete_candidate(tmp_path: Path) -> None:
    async def scenario() -> None:
        verifier, _, worktree, base, hashes, baseline, runner = await gate_setup(tmp_path)
        implement_min_total(worktree)
        result = await verifier.run_gate(
            worktree, QUALIFY_STEP, hashes, baseline, frozenset(), base
        )
        assert result.outcome == "passed", result.summary
        assert result.stage == "complete"
        assert "tests/test_orders.py::test_pagination" in result.mandatory_ids
        assert len([m for m in result.mandatory_ids if "test_qualify" in m]) == 2
        assert runner.calls[-1] == []  # full regression run

    asyncio.run(scenario())


def test_gate_rejections(tmp_path: Path) -> None:
    async def scenario() -> None:
        verifier, _, worktree, base, hashes, baseline, _ = await gate_setup(tmp_path)

        async def gate() -> tuple[str, str, str]:
            r = await verifier.run_gate(worktree, QUALIFY_STEP, hashes, baseline, frozenset(), base)
            return r.outcome, r.stage, r.summary

        assert (await gate())[:2] == ("no_change", "scope")

        implement_min_total(worktree)
        write(worktree, "tests/test_orders.py", "def test_pagination", "def test_pagination_x")
        outcome, stage, summary = await gate()
        assert (outcome, stage) == ("failed", "scope") and "outside" in summary
        await run_git(worktree, "checkout", "--", "tests/test_orders.py")

        test_file = worktree / "tests/test_qualify_min_total.py"
        original = test_file.read_bytes()
        test_file.write_bytes(original + b"\n# tampered\n")
        outcome, stage, summary = await gate()
        assert (outcome, stage) == ("failed", "scope") and "Protected" in summary
        test_file.write_bytes(original)

        write(worktree, "src/orders_api/service.py", "def format_cents", "def format_cents(:")
        assert (await gate())[:2] == ("failed", "syntax")
        write(worktree, "src/orders_api/service.py", "def format_cents(:", "def format_cents")

        write(
            worktree,
            "src/orders_api/service.py",
            'return f"{cents // 100}',
            'return f"{cents // 10}',
        )
        outcome, stage, summary = await gate()
        assert (outcome, stage) == ("failed", "regression"), summary
        assert "test_format_cents" in summary
        write(
            worktree,
            "src/orders_api/service.py",
            'return f"{cents // 10}',
            'return f"{cents // 100}',
        )

        write(
            worktree,
            "src/orders_api/service.py",
            "total=repository.count(request.min_total_cents),",
            "total=repository.count(),",
        )
        outcome, stage, summary = await gate()
        assert (outcome, stage) == ("failed", "focused")
        assert "test_min_total_filters_before_pagination" in summary
        assert "assert" in summary

    asyncio.run(scenario())


def test_gate_requires_a_case_from_every_new_module(tmp_path: Path) -> None:
    empty_module = NewTestModule(path="tests/test_nothing.py", content="X = 1\n")
    step = QUALIFY_STEP.model_copy(update={"new_tests": (*QUALIFY_STEP.new_tests, empty_module)})

    async def scenario() -> None:
        verifier, _, worktree, base, hashes, baseline, _ = await gate_setup(tmp_path, step)
        implement_min_total(worktree)
        result = await verifier.run_gate(worktree, step, hashes, baseline, frozenset(), base)
        assert (result.outcome, result.stage) == ("failed", "focused")
        assert "tests/test_nothing.py contributed no runnable case" in result.summary

    asyncio.run(scenario())


class ScriptedCrashRunner(HostRunner):
    """Times out on chosen calls to exercise the control comparison."""

    def __init__(self, crash_on: set[int]) -> None:
        super().__init__()
        self.crash_on = crash_on
        self.count = 0

    async def run(self, snapshot: Path, nodeids: Sequence[str]) -> RunnerResult:
        self.count += 1
        if self.count in self.crash_on:
            self.calls.append(list(nodeids))
            return RunnerResult(None, 124, True, "")
        return await super().run(snapshot, nodeids)


@pytest.mark.parametrize(
    ("crash_on", "expected"),
    [
        ({1, 3}, ("failed", None)),  # candidate times out twice, checkpoint completes
        ({1}, ("flaky", "flaky_test_detected")),  # identical rerun completes
        ({1, 2}, ("infra_error", "infra_unavailable")),  # the checkpoint control fails too
    ],
)
def test_timeout_control_comparison(
    tmp_path: Path, crash_on: set[int], expected: tuple[str, str | None]
) -> None:
    async def scenario() -> None:
        verifier, _, worktree, base, hashes, baseline, _ = await gate_setup(tmp_path)
        verifier.runner = ScriptedCrashRunner(crash_on)
        implement_min_total(worktree)
        result = await verifier.run_gate(
            worktree, QUALIFY_STEP, hashes, baseline, frozenset(), base
        )
        assert result.stage == "timeout"
        assert (result.outcome, result.pause_reason) == expected

    asyncio.run(scenario())


def test_snapshot_excludes_secrets_and_git(tmp_path: Path) -> None:
    async def scenario() -> None:
        _, workspace, worktree, *_ = await make_worktree(tmp_path)
        (worktree / ".env").write_text("TOKEN=secret")
        (worktree / "notes.txt").write_text("visible")
        snapshot = await snapshot_worktree(workspace, worktree)
        try:
            assert (snapshot / "notes.txt").exists()
            assert (snapshot / "src/orders_api/service.py").exists()
            assert not (snapshot / ".env").exists()
            assert not (snapshot / ".git").exists()
        finally:
            shutil.rmtree(snapshot)

    asyncio.run(scenario())


def test_docker_runner_command_sets_read_only_cache_env(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    cmd = DockerRunner(cfg.docker).command(tmp_path, "test-container", ["ruff", "check", "."])
    assert "RUFF_CACHE_DIR=/tmp/.ruff_cache" in cmd
    assert "MYPY_CACHE_DIR=/tmp/.mypy_cache" in cmd
    assert "PYTHONPYCACHEPREFIX=/tmp/.pycache" in cmd
    assert "XDG_CACHE_HOME=/tmp/.cache" in cmd
    assert cmd[-3:] == ["ruff", "check", "."]


def test_verifier_check_commands_pass_fail_and_missing_runner(tmp_path: Path) -> None:
    class _NoCheckRunner(HostRunner):
        run_check = None  # type: ignore[assignment]

    async def scenario() -> None:
        verifier, _, worktree, base, hashes, baseline, _ = await gate_setup(tmp_path)
        verifier.config = verifier.config.model_copy(
            update={
                "docker": verifier.config.docker.model_copy(
                    update={"check_commands": ((sys.executable, "-c", "print('lint ok')"),)}
                )
            }
        )
        implement_min_total(worktree)
        passed = await verifier.run_gate(
            worktree, QUALIFY_STEP, hashes, baseline, frozenset(), base
        )
        assert (passed.outcome, passed.stage) == ("passed", "complete"), passed.summary
        assert await verifier.run_checks(worktree) is None

        verifier.config = verifier.config.model_copy(
            update={
                "docker": verifier.config.docker.model_copy(
                    update={
                        "check_commands": (
                            (sys.executable, "-c", "import sys; print('lint err'); sys.exit(1)"),
                            (sys.executable, "-c", "import sys; print('fmt err'); sys.exit(2)"),
                        )
                    }
                )
            }
        )
        service_path = worktree / "src/orders_api/service.py"
        service_path.write_text(service_path.read_text().rstrip("\n"))
        failed = await verifier.run_gate(
            worktree, QUALIFY_STEP, hashes, baseline, frozenset(), base
        )
        assert (failed.outcome, failed.stage) == ("failed", "checks")
        assert "lint err" in failed.summary and "fmt err" in failed.summary
        assert "src/orders_api/service.py (missing trailing newline)" in failed.summary
        service_path.write_text(service_path.read_text() + "\n")
        baseline_fail = await verifier.run_checks(worktree)
        assert baseline_fail is not None and "lint err" in baseline_fail

        verifier.runner = _NoCheckRunner()
        infra = await verifier.run_gate(worktree, QUALIFY_STEP, hashes, baseline, frozenset(), base)
        assert (infra.outcome, infra.stage, infra.pause_reason) == (
            "infra_error",
            "timeout",
            PauseReason.INFRA_UNAVAILABLE,
        )

    asyncio.run(scenario())


class ScriptedTimeoutCheckRunner(HostRunner):
    def __init__(self, timeout_calls: set[int]) -> None:
        super().__init__()
        self.timeout_calls = timeout_calls
        self.check_count = 0

    async def run_check(self, snapshot: Path, argv: Sequence[str]) -> CheckResult:
        self.check_count += 1
        if self.check_count in self.timeout_calls:
            return CheckResult(tuple(argv), 124, True, "check timed out")
        return await super().run_check(snapshot, argv)


@pytest.mark.parametrize(
    ("timeout_calls", "expected"),
    [
        ({1, 3}, ("failed", None)),
        ({1}, ("flaky", PauseReason.FLAKY_TEST_DETECTED)),
        ({1, 2}, ("infra_error", PauseReason.INFRA_UNAVAILABLE)),
    ],
)
def test_check_command_timeout_control_comparison(
    tmp_path: Path, timeout_calls: set[int], expected: tuple[str, PauseReason | None]
) -> None:
    async def scenario() -> None:
        verifier, _, worktree, base, hashes, baseline, _ = await gate_setup(tmp_path)
        verifier.config = verifier.config.model_copy(
            update={
                "docker": verifier.config.docker.model_copy(
                    update={"check_commands": ((sys.executable, "-c", "pass"),)}
                )
            }
        )
        verifier.runner = ScriptedTimeoutCheckRunner(timeout_calls)
        implement_min_total(worktree)
        result = await verifier.run_gate(
            worktree, QUALIFY_STEP, hashes, baseline, frozenset(), base
        )
        assert result.stage == "timeout"
        assert (result.outcome, result.pause_reason) == expected

    asyncio.run(scenario())


# ---------------------------------------------------------------- opt-in Docker


@pytest.mark.skipif(
    os.environ.get("SPECRAIL_DOCKER_TESTS") != "1", reason="set SPECRAIL_DOCKER_TESTS=1"
)
def test_docker_gate_and_import_location(tmp_path: Path) -> None:
    async def scenario() -> None:
        cfg, workspace, worktree, base = await make_worktree(
            tmp_path, check_commands=(("python", "-m", "py_compile", "src/orders_api/service.py"),)
        )
        runner = DockerRunner(cfg.docker)
        snapshot = await snapshot_worktree(workspace, worktree)
        try:
            located = await runner.check_import(snapshot, "orders_api")
            check_res = await runner.run_check(
                snapshot, ("python", "-m", "py_compile", "src/orders_api/service.py")
            )
            assert check_res.returncode == 0 and not check_res.timed_out
        finally:
            shutil.rmtree(snapshot)
        assert located.startswith("/workspace/src/orders_api/")
        verifier = Verifier(cfg, workspace=workspace)
        baseline = await verifier.run_baseline(worktree)
        assert baseline.exitstatus == 0, baseline.collect_errors
        assert await verifier.run_checks(worktree) is None
        await workspace.materialize_new_tests(worktree, QUALIFY_STEP)
        hashes = await workspace.snapshot_protected_hashes(worktree)
        implement_min_total(worktree)
        result = await verifier.run_gate(
            worktree, QUALIFY_STEP, hashes, baseline.passed_ids, frozenset(), base
        )
        assert result.outcome == "passed", result.summary

    subprocess.run(
        ["docker", "image", "inspect", "specrail-orders-api-test:latest"],
        check=True,
        capture_output=True,
    )
    asyncio.run(scenario())
