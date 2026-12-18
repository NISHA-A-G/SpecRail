from __future__ import annotations

import ast
import hashlib
import json
from enum import StrEnum
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from specrail.paths import relative_path

STRICT_CFG = ConfigDict(strict=True, extra="forbid", frozen=True, hide_input_in_errors=True)


class WriteOperation(StrEnum):
    EDIT = "edit"
    CREATE = "create"


class Fact(BaseModel):
    model_config = STRICT_CFG
    statement: Annotated[str, Field(pattern=r"\S", min_length=1, max_length=1000)]
    source: Annotated[str, Field(pattern=r"\S", min_length=1, max_length=500)]


class WritePermission(BaseModel):
    model_config = STRICT_CFG
    path: Annotated[str, Field(min_length=1)]
    operation: WriteOperation

    @field_validator("path")
    @classmethod
    def check_path(cls, v: str) -> str:
        return relative_path(v)


class NewTestModule(BaseModel):
    model_config = STRICT_CFG
    path: Annotated[str, Field(min_length=1)]
    content: Annotated[str, Field(min_length=1)]

    @field_validator("path")
    @classmethod
    def check_test_path(cls, v: str) -> str:
        norm = relative_path(v)
        if not norm.endswith(".py"):
            raise ValueError(f"New test module must end with .py: {norm!r}")
        return norm

    @field_validator("content")
    @classmethod
    def check_python_syntax(cls, v: str) -> str:
        try:
            ast.parse(v)
        except SyntaxError as exc:
            raise ValueError(f"Invalid Python syntax in new_tests module: {exc}") from exc
        return v


class Step(BaseModel):
    model_config = STRICT_CFG
    id: Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[a-z0-9][a-z0-9_-]*$")]
    objective: Annotated[str, Field(pattern=r"\S", min_length=1, max_length=2000)]
    instructions: Annotated[str, Field(pattern=r"\S", min_length=1, max_length=8000)]
    references: tuple[str, ...] = ()
    writes: Annotated[tuple[WritePermission, ...], Field(min_length=1)]
    existing_tests: tuple[str, ...] = ()
    new_tests: tuple[NewTestModule, ...] = ()

    @field_validator("references")
    @classmethod
    def check_refs(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(relative_path(p) for p in v)

    @field_validator("existing_tests")
    @classmethod
    def check_selectors(cls, items: tuple[str, ...]) -> tuple[str, ...]:
        for item in items:
            path, sep, case = item.partition("::")
            if (
                not relative_path(path).endswith(".py")
                or not sep
                or not case.strip()
                or not item.isprintable()
            ):
                raise ValueError("Expected an exact pytest node ID: path.py::test_name")
        if len(items) != len(set(items)):
            raise ValueError("Duplicate test selector")
        return items

    def assignment_hash(self) -> str:
        data = self.model_dump(mode="json", exclude={"id", "references"})
        for key in ("writes", "new_tests"):
            data[key].sort(key=lambda entry: entry["path"])
        data["existing_tests"].sort()
        return hashlib.sha256(
            json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()

    @model_validator(mode="after")
    def check_step_invariants(self) -> Self:
        if not self.existing_tests and not self.new_tests:
            raise ValueError(
                f"Step {self.id!r} must declare at least one existing_test or new_test"
            )
        write_paths = [w.path for w in self.writes]
        if len(write_paths) != len(set(write_paths)):
            raise ValueError(f"Step {self.id!r} contains duplicate write paths")
        test_paths = [t.path for t in self.new_tests]
        if len(test_paths) != len(set(test_paths)):
            raise ValueError(f"Step {self.id!r} contains duplicate new_tests paths")
        if set(write_paths).intersection(test_paths):
            raise ValueError("Tests cannot also be source writes")
        return self


class Plan(BaseModel):
    model_config = STRICT_CFG
    schema_version: Literal[1]
    base_commit: Annotated[str, Field(pattern=r"^[0-9a-f]{40}$")]
    goal: Annotated[str, Field(pattern=r"\S", min_length=1, max_length=4000)]
    context: tuple[Fact, ...] = ()
    steps: Annotated[tuple[Step, ...], Field(min_length=1)]

    @field_validator("schema_version", mode="before")
    @classmethod
    def check_version(cls, value: object) -> object:
        if type(value) is not int:
            raise ValueError("schema_version must be an integer")
        return value

    @model_validator(mode="after")
    def check_plan_invariants(self) -> Self:
        ids = [s.id for s in self.steps]
        if len(ids) != len(set(ids)):
            raise ValueError("Plan step IDs must be unique")
        tests: set[str] = set()
        sources: set[str] = set()
        for step in self.steps:
            for permission in step.writes:
                if permission.operation == WriteOperation.CREATE and permission.path in sources:
                    raise ValueError(f"Creation after prior write: {permission.path}")
                sources.add(permission.path)
            for test in step.new_tests:
                if test.path in tests:
                    raise ValueError(f"Duplicate test module: {test.path}")
                tests.add(test.path)
        if sources & tests:
            raise ValueError("Plan allows writing a protected test")
        return self


class RunState(StrEnum):
    PREPARING = "preparing"
    RUNNING = "running"
    PAUSED = "paused"
    STOPPED = "stopped"
    SUCCEEDED = "succeeded"


ALLOWED_TRANSITIONS: dict[RunState, frozenset[RunState]] = {
    RunState.PREPARING: frozenset({RunState.RUNNING, RunState.PAUSED, RunState.STOPPED}),
    RunState.RUNNING: frozenset({RunState.PAUSED, RunState.STOPPED, RunState.SUCCEEDED}),
    RunState.PAUSED: frozenset({RunState.PREPARING, RunState.STOPPED}),
    RunState.STOPPED: frozenset(),
    RunState.SUCCEEDED: frozenset(),
}


class PauseReason(StrEnum):
    DIRTY_CHECKOUT = "dirty_checkout"
    BASELINE_FAILED = "baseline_failed"
    STEP_ENTRY_ERROR = "step_entry_error"
    PRE_EDIT_TEST_ERROR = "pre_edit_test_error"
    MAX_ATTEMPTS_REACHED = "max_attempts_reached"
    AGENT_BLOCKED = "agent_blocked"
    TIME_BUDGET_EXCEEDED = "time_budget_exceeded"
    INFRA_UNAVAILABLE = "infra_unavailable"
    FLAKY_TEST_DETECTED = "flaky_test_detected"
    RECONCILIATION_MISMATCH = "reconciliation_mismatch"
    INTERRUPTED = "interrupted"


class Contract(BaseModel):
    model_config = STRICT_CFG


class PhaseResult(Contract):
    outcome: Literal["passed", "failed", "skipped"]
    duration: float = Field(ge=0)
    wasxfail: str | None = None
    longrepr: str = ""


class CaseResult(Contract):
    phases: dict[Literal["setup", "call", "teardown"], PhaseResult]

    @property
    def passed(self) -> bool:
        return len(self.phases) == 3 and all(
            phase.outcome == "passed" and phase.wasxfail is None for phase in self.phases.values()
        )


class CollectionError(Contract):
    nodeid: str
    longrepr: str


class VerificationReport(Contract):
    exitstatus: int
    collected: tuple[str, ...]
    collect_errors: tuple[CollectionError, ...]
    outcomes: dict[str, CaseResult]

    @property
    def passed_ids(self) -> frozenset[str]:
        return frozenset(
            node for node in self.collected if node in self.outcomes and self.outcomes[node].passed
        )


class GateResult(Contract):
    outcome: Literal["passed", "failed", "infra_error", "flaky", "no_change"]
    stage: Literal["scope", "syntax", "focused", "regression", "checks", "timeout", "complete"]
    summary: str
    focused: VerificationReport | None = None
    regression: VerificationReport | None = None
    mandatory_ids: frozenset[str] = frozenset()
    pause_reason: PauseReason | None = None

    @model_validator(mode="after")
    def require_evidence(self) -> Self:
        if self.outcome == "passed":
            if (
                self.stage != "complete"
                or self.pause_reason
                or not self.mandatory_ids
                or not self.focused
            ):
                raise ValueError("Passing requires a completed focused gate and mandatory cases")
            for report in (self.focused, self.regression or self.focused):
                if (
                    report.exitstatus
                    or report.collect_errors
                    or not self.mandatory_ids <= report.passed_ids
                ):
                    raise ValueError("Mandatory cases must pass in both runs")
        elif self.outcome in {"infra_error", "flaky"} and not self.pause_reason:
            raise ValueError("An infrastructure or flaky result must pause")
        return self


class UsageEvent(Contract):
    model_id: str
    prompt_tokens: int = Field(ge=0)
    completion_tokens: int = Field(ge=0)
    tool_calls: int = Field(ge=0)
    duration_ms: int = Field(ge=0)


class StepExecutionOutcome(Contract):
    summary: str
    pause_reason: PauseReason | None = None
    missing_paths: tuple[str, ...] = ()
    evidence: str = ""


class StartPlanResult(Contract):
    run_id: str
    state: RunState
    branch_name: str
    revision: int = Field(ge=1)


class RunStatusResult(StartPlanResult):
    active_step_id: str | None
    active_step_index: int = Field(ge=0)
    total_steps: int = Field(ge=1)
    failed_attempts: int = Field(ge=0)
    active_elapsed_s: float = Field(ge=0)
    current_commit: str
    pause_reason: PauseReason | None
    pause_summary: str | None = Field(
        default=None, description="Redacted explanation of the current pause, when available."
    )
    available_actions: tuple[str, ...]


class AttemptDiff(Contract):
    attempt_index: int = Field(ge=0)
    candidate_hash: str
    changed_paths: tuple[str, ...]
    diff_lines: int = Field(ge=0)


class InspectRunResult(Contract):
    run_id: str
    objective: str
    checkpoint: str
    changed_paths: tuple[str, ...]
    diff: str
    page: int = Field(ge=1)
    total_pages: int = Field(ge=1)
    pre_edit_evidence: VerificationReport | None
    attempts: tuple[GateResult, ...]
    attempt_index: int | None = Field(
        default=None,
        ge=0,
        description="Index into attempts when diff shows a recorded attempt; None for live worktree.",
    )
    attempt_diffs: tuple[AttemptDiff, ...] = Field(
        default=(),
        description="Per-attempt diff metadata; pass attempt_index to inspect a specific attempt's diff.",
    )


class UpdatePlanResult(StartPlanResult):
    active_assignment_changed: bool


# MCP argument models. Keep server tool signatures aligned with these fields.
NonBlank = Annotated[str, Field(pattern=r"\S")]


class StartPlanRequest(Contract):
    request_id: NonBlank
    plan: Plan


class RunRequest(Contract):
    run_id: NonBlank


class InspectRunRequest(RunRequest):
    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=120, ge=1)
    attempt_index: int | None = Field(default=None, ge=0)


class StopPlanRequest(RunRequest):
    reason: NonBlank = "user_requested"


class RevisionRequest(RunRequest):
    expected_revision: int = Field(ge=1)


class UpdatePlanRequest(RevisionRequest):
    remaining_steps: tuple[Step, ...] = Field(min_length=1)
    reason: NonBlank


class ResumePlanRequest(RevisionRequest):
    extend_budget_s: int = Field(default=0, ge=0)
