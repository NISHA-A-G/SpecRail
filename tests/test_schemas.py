"""Control-plane use of the shared schemas: MCP payload decoding, evidence rules, redaction."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from mcp.server.mcpserver.utilities.func_metadata import func_metadata
from pydantic import ValidationError

from specrail.coordinator import _expected_missing_symbol, plan_from_payload, redact
from specrail.mcp_server import PlanArg, StepsArg
from specrail.schemas import (
    AttemptDiff,
    CaseResult,
    GateResult,
    InspectRunResult,
    PauseReason,
    PhaseResult,
    Plan,
    RunState,
    RunStatusResult,
    Step,
    VerificationReport,
)

ROOT = Path(__file__).resolve().parents[1]


def _payload() -> dict[str, object]:
    data: dict[str, object] = json.loads((ROOT / "examples/plan.json").read_bytes())
    return data


async def _start(request_id: str, plan: PlanArg) -> None: ...


async def _update(run_id: str, remaining_steps: StepsArg) -> None: ...


def test_decoded_payload_round_trips_through_json(sample_plan: Plan) -> None:
    payload = _payload()
    with pytest.raises(ValidationError):
        Plan.model_validate(payload)  # Strict tuples reject decoded JSON lists directly.
    assert plan_from_payload(payload) == sample_plan
    assert plan_from_payload(sample_plan) is sample_plan


def test_mcp_arguments_keep_plan_schema_and_correction_messages(sample_plan: Plan) -> None:
    meta = func_metadata(_start)
    schema = meta.arg_model.model_json_schema()
    assert schema["properties"]["plan"] == {"$ref": "#/$defs/Plan"}
    assert set(schema["$defs"]["Plan"]["properties"]) == set(Plan.model_fields)
    parsed = meta.arg_model.model_validate({"request_id": "r", "plan": _payload()})
    assert parsed.plan == sample_plan  # type: ignore[attr-defined]

    bad = _payload() | {"surprise": True}
    with pytest.raises(ValidationError) as excinfo:
        meta.arg_model.model_validate({"request_id": "r", "plan": bad})
    assert "surprise: Extra inputs are not permitted" in str(excinfo.value)


def test_step_list_arguments_decode_and_reject_empty(sample_plan: Plan) -> None:
    meta = func_metadata(_update)
    steps = _payload()["steps"]
    parsed = meta.arg_model.model_validate({"run_id": "r", "remaining_steps": steps})
    assert parsed.remaining_steps == sample_plan.steps  # type: ignore[attr-defined]
    with pytest.raises(ValidationError):
        meta.arg_model.model_validate({"run_id": "r", "remaining_steps": []})


def test_assignment_hash_ignores_selector_order(sample_step: Step) -> None:
    data = sample_step.model_dump(mode="json")
    data["existing_tests"] = [*data["existing_tests"], "tests/test_orders.py::test_unfiltered"]
    first = Step.model_validate_json(json.dumps(data))
    data["existing_tests"].reverse()
    assert Step.model_validate_json(json.dumps(data)).assignment_hash() == first.assignment_hash()


def _report(outcome: str = "passed") -> VerificationReport:
    phase = PhaseResult.model_validate_json(json.dumps({"outcome": outcome, "duration": 0.1}))
    return VerificationReport(
        exitstatus=0 if outcome == "passed" else 1,
        collected=("tests/t.py::a",),
        collect_errors=(),
        outcomes={
            "tests/t.py::a": CaseResult(phases={"setup": phase, "call": phase, "teardown": phase})
        },
    )


def test_gate_result_requires_evidence_for_pass_and_pause_for_infra() -> None:
    GateResult(
        outcome="passed",
        stage="complete",
        summary="ok",
        focused=_report(),
        mandatory_ids=frozenset({"tests/t.py::a"}),
    )
    with pytest.raises(ValidationError):
        GateResult(outcome="passed", stage="complete", summary="claim", focused=_report())
    with pytest.raises(ValidationError):
        GateResult(
            outcome="passed",
            stage="complete",
            summary="ok",
            focused=_report("skipped"),
            mandatory_ids=frozenset({"tests/t.py::a"}),
        )
    with pytest.raises(ValidationError):
        GateResult(outcome="infra_error", stage="timeout", summary="docker down")
    no_change = GateResult(outcome="no_change", stage="scope", summary="nothing")
    assert GateResult.model_validate_json(no_change.model_dump_json()) == no_change
    checks_fail = GateResult(outcome="failed", stage="checks", summary="Check failed")
    assert GateResult.model_validate_json(checks_fail.model_dump_json()) == checks_fail


def test_status_result_serializes_for_structured_output() -> None:
    status = RunStatusResult(
        run_id="r",
        state=RunState.PAUSED,
        branch_name="specrail/r-x",
        revision=2,
        active_step_id="x",
        active_step_index=0,
        total_steps=1,
        failed_attempts=1,
        active_elapsed_s=1.5,
        current_commit="a" * 40,
        pause_reason=PauseReason.STEP_ENTRY_ERROR,
        pause_summary="Edit target is missing",
        available_actions=("get_status",),
    )
    assert json.loads(status.model_dump_json())["state"] == "paused"
    assert RunStatusResult.model_validate_json(status.model_dump_json()) == status
    legacy = status.model_dump_json(exclude={"pause_summary"})
    assert RunStatusResult.model_validate_json(legacy).pause_summary is None


def test_inspect_run_result_serializes_and_accepts_legacy_payloads() -> None:
    result = InspectRunResult(
        run_id="r",
        objective="obj",
        checkpoint="a" * 40,
        changed_paths=("src/a.py",),
        diff="--- a/src/a.py\n+++ b/src/a.py",
        page=1,
        total_pages=1,
        pre_edit_evidence=None,
        attempts=(),
        attempt_index=0,
        attempt_diffs=(
            AttemptDiff(
                attempt_index=0,
                candidate_hash="h0",
                changed_paths=("src/a.py",),
                diff_lines=2,
            ),
        ),
    )
    assert InspectRunResult.model_validate_json(result.model_dump_json()) == result
    legacy = result.model_dump_json(exclude={"attempt_index", "attempt_diffs"})
    decoded = InspectRunResult.model_validate_json(legacy)
    assert decoded.attempt_index is None and decoded.attempt_diffs == ()


@pytest.mark.parametrize(
    ("longrepr", "creations", "expected"),
    [
        ("ImportError: cannot import name 'DateRange' from 'orders_api.schemas'", [], True),
        ("AttributeError: module 'orders_api' has no attribute 'export'", [], True),
        (
            "ModuleNotFoundError: No module named 'orders_api.ranges'",
            ["src/orders_api/ranges.py"],
            True,
        ),
        ("ModuleNotFoundError: No module named 'freezegun'", ["src/orders_api/ranges.py"], False),
        ("SyntaxError: invalid syntax\nImportError", [], False),
        ("fixture 'client' not found", [], False),
    ],
)
def test_pre_edit_missing_symbol_classification(
    longrepr: str, creations: list[str], expected: bool
) -> None:
    assert _expected_missing_symbol(longrepr, creations) is expected


def test_redaction_strips_ansi_and_secrets() -> None:
    text = "\x1b[31mAPI_KEY=hunter2\x1b[0m token: abc sk-0123456789abcdefghij configured-secret"
    cleaned = redact(text, ("configured-secret",))
    assert "\x1b" not in cleaned
    for secret in ("hunter2", "abc", "sk-0123", "configured-secret"):
        assert secret not in cleaned
    assert redact("plain EMPTY text", ("EMPTY",)) == "plain EMPTY text"
