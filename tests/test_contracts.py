import json
import tomllib
from pathlib import Path, PureWindowsPath

import pytest
from pydantic import ValidationError

from conftest import render_config
from specrail.config import Budgets, ProjectConfig, context_limits, load_config
from specrail.schemas import (
    ALLOWED_TRANSITIONS,
    GateResult,
    Plan,
    RunState,
    Step,
    VerificationReport,
)


def test_roundtrip(sample_plan: Plan, project_config: ProjectConfig) -> None:
    project_config.check_plan_paths(sample_plan)
    assert Plan.model_validate_json(sample_plan.model_dump_json()) == sample_plan
    schema = Path(".claude/skills/spec/plan_schema.json")
    assert json.loads(schema.read_bytes()) == Plan.model_json_schema()


@pytest.mark.parametrize(
    "bad", ["/tmp/file", "../file", "./x", ".git/config", "src/*", "x\\y", "a//b", "x\x00y"]
)
def test_bad_paths(sample_step: Step, bad: str) -> None:
    data = sample_step.model_dump(mode="json")
    data["writes"][0]["path"] = bad
    with pytest.raises(ValidationError):
        Step.model_validate_json(json.dumps(data))


@pytest.mark.parametrize("bad", ["-k", "@args", "../test.py::test", "tests/test.py", "a.py::", ""])
def test_bad_selectors(sample_step: Step, bad: str) -> None:
    data = sample_step.model_dump(mode="json")
    data["existing_tests"] = [bad]
    with pytest.raises(ValidationError):
        Step.model_validate_json(json.dumps(data))


@pytest.mark.parametrize(
    "bad", ["tests/test.py", "src/orders_api2/a.py", "src/orders_api/conftest.py"]
)
def test_protected_paths(sample_plan: Plan, project_config: ProjectConfig, bad: str) -> None:
    data = sample_plan.model_dump(mode="json")
    data["steps"][0]["writes"][0]["path"] = bad
    with pytest.raises(ValueError, match="Unauthorized"):
        project_config.check_plan_paths(Plan.model_validate_json(json.dumps(data)))


def test_check_plan_paths_reports_all_violations(
    sample_plan: Plan, project_config: ProjectConfig
) -> None:
    data = sample_plan.model_dump(mode="json")
    data["steps"][0]["writes"][0]["path"] = "docs/auth.md"
    data["steps"][0]["new_tests"][0]["path"] = "tests/conftest.py"
    data["steps"][1]["writes"][0]["path"] = "pyproject.toml"
    data["steps"][1]["new_tests"][0]["path"] = "src/orders_api/test_wrong_root.py"
    plan = Plan.model_validate_json(json.dumps(data))
    with pytest.raises(ValueError, match="Unauthorized") as excinfo:
        project_config.check_plan_paths(plan)
    message = str(excinfo.value)
    for bad in (
        "docs/auth.md",
        "tests/conftest.py",
        "pyproject.toml",
        "src/orders_api/test_wrong_root.py",
    ):
        assert bad in message


def test_creation_then_edit(sample_plan: Plan) -> None:
    data = sample_plan.model_dump(mode="json")
    data["steps"][0]["writes"][1]["operation"] = "create"
    Plan.model_validate_json(json.dumps(data))
    data["steps"][1]["writes"][0]["operation"] = "create"
    with pytest.raises(ValidationError):
        Plan.model_validate_json(json.dumps(data))


def test_assignment_identity(sample_step: Step) -> None:
    renamed = sample_step.model_copy(
        update={"id": "other", "references": (), "writes": sample_step.writes[::-1]}
    )
    assert renamed.assignment_hash() == sample_step.assignment_hash()
    assert (
        sample_step.model_copy(update={"objective": "Different"}).assignment_hash()
        != sample_step.assignment_hash()
    )


@pytest.mark.parametrize(
    "change",
    [
        {"writes": []},
        {"existing_tests": [], "new_tests": []},
        {"image": "other"},
        {"new_tests": [{"path": "tests/test.py", "content": "def ("}]},
    ],
)
def test_invalid_step(sample_step: Step, change: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        Step.model_validate_json(json.dumps(sample_step.model_dump(mode="json") | change))


def test_windows_fixture_path_round_trips_through_toml() -> None:
    repo = PureWindowsPath(r"C:\Users\tester\new project\orders_api")
    assert PureWindowsPath(tomllib.loads(render_config(repo))["repo_path"]) == repo


def test_config_environment(config_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SPECRAIL_CONFIG", str(config_file))
    monkeypatch.setenv("SPECRAIL_INFERENCE__API_KEY", "dummy-token")
    cfg = load_config()
    assert cfg.inference.api_key.get_secret_value() == "dummy-token"
    assert "dummy-token" not in repr(cfg)
    inside = cfg.repo_path / "config.toml"
    inside.write_bytes(config_file.read_bytes())
    with pytest.raises(ValueError, match="outside"):
        load_config(inside)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("65534:65534", "0:0"),
        ("= 120", '= "120"'),
        ("32768", "4096"),
        ("max_failed_attempts", "typo"),
    ],
)
def test_bad_config(config_file: Path, old: str, new: str) -> None:
    config_file.write_text(config_file.read_text().replace(old, new))
    with pytest.raises(ValidationError):
        load_config(config_file)


def test_context_limits_and_192k_budgets(config_file: Path) -> None:
    text = (
        config_file.read_text()
        .replace("context_window = 32768", "context_window = 196608")
        .replace("max_output_tokens = 4096", "max_output_tokens = 32768")
        .replace("max_failed_attempts = 3", "max_failed_attempts = 5")
    )
    config_file.write_text(text)
    cfg = load_config(config_file)
    assert cfg.inference.context_window == 196608
    assert cfg.inference.max_output_tokens == 32768
    assert cfg.budgets.max_failed_attempts == 5

    with pytest.raises(ValidationError):
        Budgets(max_failed_attempts=11)

    low = context_limits(32_768)
    high = context_limits(196_608)
    assert (low.read_default_lines, low.read_lines, low.diff_chars) == (400, 800, 8000)
    assert (high.read_default_lines, high.read_lines, high.read_chars) == (800, 1600, 128_000)
    assert (high.diff_chars, high.failure_report_chars, high.failure_case_chars) == (
        48_000,
        36_000,
        6_000,
    )
    assert (high.inline_test_chars, high.pinned_recent_groups) == (24_576, 6)


@pytest.mark.parametrize("phase", ["setup", "call", "teardown"])
@pytest.mark.parametrize("outcome", ["failed", "skipped", "missing", "xfail", "passed"])
def test_mandatory_case(phase: str, outcome: str) -> None:
    phases = {key: {"outcome": "passed", "duration": 0.1} for key in ("setup", "call", "teardown")}
    if outcome == "missing":
        del phases[phase]
    elif outcome == "xfail":
        phases[phase]["wasxfail"] = "expected"
    else:
        phases[phase]["outcome"] = outcome
    report = VerificationReport.model_validate_json(
        json.dumps(
            {
                "exitstatus": 0,
                "collected": ["node"],
                "collect_errors": [],
                "outcomes": {"node": {"phases": phases}},
            }
        )
    )

    def gate() -> GateResult:
        return GateResult(
            outcome="passed",
            stage="complete",
            summary="all",
            focused=report,
            mandatory_ids=frozenset({"node"}),
        )

    if outcome == "passed":
        assert gate().focused == report
    else:
        with pytest.raises(ValidationError):
            gate()


def test_terminal_states() -> None:
    assert set(ALLOWED_TRANSITIONS) == set(RunState)
    assert not ALLOWED_TRANSITIONS[RunState.STOPPED]
    assert not ALLOWED_TRANSITIONS[RunState.SUCCEEDED]


@pytest.mark.parametrize(
    "change",
    [
        {"schema_version": True},
        {"schema_version": "1"},
        {"schema_version": 2},
        {"goal": " "},
        {"steps": []},
        {"base_commit": "abc"},
        {"run_id": "x"},
    ],
)
def test_strict_plan(sample_plan: Plan, change: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        Plan.model_validate_json(json.dumps(sample_plan.model_dump(mode="json") | change))


def test_duplicate_steps_and_test_modules(sample_plan: Plan) -> None:
    data = sample_plan.model_dump(mode="json")
    first, second = data["steps"]
    second["id"] = first["id"]
    with pytest.raises(ValidationError, match="unique"):
        Plan.model_validate_json(json.dumps(data))
    second["id"] = "different"
    second["new_tests"] = first["new_tests"]
    with pytest.raises(ValidationError, match="Duplicate test module"):
        Plan.model_validate_json(json.dumps(data))


def test_mcp_requests(sample_plan: Plan) -> None:
    from specrail.schemas import (
        InspectRunRequest,
        ResumePlanRequest,
        StartPlanRequest,
        UpdatePlanRequest,
    )

    request = StartPlanRequest(request_id="1", plan=sample_plan)
    assert StartPlanRequest.model_validate_json(request.model_dump_json()) == request
    inspect_req = InspectRunRequest(run_id="run", attempt_index=0)
    assert InspectRunRequest.model_validate_json(inspect_req.model_dump_json()) == inspect_req
    with pytest.raises(ValidationError):
        InspectRunRequest(run_id="run", attempt_index=-1)
    with pytest.raises(ValidationError):
        InspectRunRequest.model_validate({"run_id": "run", "attempt_index": True})
    with pytest.raises(ValidationError):
        ResumePlanRequest(run_id="run", expected_revision=1, extend_budget_s=-1)
    with pytest.raises(ValidationError):
        UpdatePlanRequest(run_id="run", expected_revision=1, remaining_steps=(), reason="none")


def test_docker_check_commands_config(config_file: Path) -> None:
    assert load_config(config_file).docker.check_commands == ()
    base = config_file.read_text()
    config_file.write_text(
        base.replace(
            "check_commands = []",
            'check_commands = [["ruff", "check", "."], ["ruff", "format", "--check", "."]]',
        )
    )
    cfg = load_config(config_file)
    assert cfg.docker.check_commands == (
        ("ruff", "check", "."),
        ("ruff", "format", "--check", "."),
    )

    for bad_line in (
        "check_commands = [[]]",
        'check_commands = [[""]]',
        'check_commands = [["python\\u0000"]]',
    ):
        config_file.write_text(base.replace("check_commands = []", bad_line))
        with pytest.raises(ValidationError):
            load_config(config_file)
