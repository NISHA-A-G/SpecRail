"""SpecRail stdio MCP server. Stdout carries MCP JSON-RPC only; logs go to stderr."""

from __future__ import annotations

import importlib
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Annotated, Any, cast

import anyio
import structlog
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BeforeValidator, Field, TypeAdapter, ValidationError

from specrail.config import ProjectConfig, load_config
from specrail.coordinator import Coordinator, CoordinatorError, format_validation_error
from specrail.logging_config import configure_logging
from specrail.protocols import StepRunnerProtocol, VerifierProtocol, WorkspaceProtocol
from specrail.schemas import (
    InspectRunRequest,
    InspectRunResult,
    Plan,
    ResumePlanRequest,
    RunStatusResult,
    StartPlanRequest,
    StartPlanResult,
    Step,
    StopPlanRequest,
    UpdatePlanRequest,
    UpdatePlanResult,
)
from specrail.storage import Storage, StorageError, default_state_dir

log = structlog.get_logger("specrail.mcp")

_STEPS = TypeAdapter(tuple[Step, ...])


def _json_round_trip[T](adapter: Callable[[str], T]) -> Callable[[object], object]:
    def convert(value: object) -> object:
        try:
            return adapter(json.dumps(value))
        except ValidationError as exc:
            raise ValueError(format_validation_error(exc)) from None
        except TypeError as exc:
            raise ValueError(f"Expected JSON data: {exc}") from None

    return convert


PlanArg = Annotated[Plan, BeforeValidator(_json_round_trip(Plan.model_validate_json))]
StepsArg = Annotated[
    tuple[Step, ...], BeforeValidator(_json_round_trip(_STEPS.validate_json)), Field(min_length=1)
]


async def _call[T](operation: Callable[[], Awaitable[T]]) -> T:
    try:
        return await operation()
    except (CoordinatorError, StorageError, ValidationError, ValueError) as exc:
        raise ToolError(str(exc)) from exc


def build_server(coordinator: Coordinator) -> MCPServer[Coordinator]:
    @asynccontextmanager
    async def lifespan(_: MCPServer[Coordinator]) -> AsyncIterator[Coordinator]:
        async with anyio.create_task_group() as tg:
            coordinator.bind(tg)
            await coordinator.recover()
            try:
                yield coordinator
            finally:
                with anyio.move_on_after(0.3, shield=True):
                    await coordinator.shutdown()
                tg.cancel_scope.cancel()

    server: MCPServer[Coordinator] = MCPServer(
        name="specrail",
        instructions=(
            "SpecRail executes a typed implementation plan with a local coding model. "
            "Submit plans with start_plan, then check progress on demand with get_status. "
            "Use inspect_run, update_plan, resume_plan and stop_plan to recover."
        ),
        lifespan=lifespan,
    )

    @server.tool(structured_output=True)
    async def start_plan(request_id: str, plan: PlanArg) -> StartPlanResult:
        """Validate a typed plan, reserve the repository and start the background run.

        Rules: each step requires >=1 source path in `writes` (never tests/configs; no empty
        test-only steps) and >=1 check in `existing_tests` (exact `path.py::test_name` node
        IDs, never bare filenames) or `new_tests` (fresh `.py` modules). Returns immediately.
        """
        return await _call(
            lambda: coordinator.start_plan(StartPlanRequest(request_id=request_id, plan=plan))
        )

    @server.tool(structured_output=True)
    async def get_status(run_id: str) -> RunStatusResult:
        """Return state, step, attempts, elapsed time, pause reason and summary, and next actions."""

        async def status() -> RunStatusResult:
            return coordinator.get_status(run_id)

        return await _call(status)

    @server.tool(structured_output=True)
    async def inspect_run(
        run_id: str,
        page: int = 1,
        page_size: int = 120,
        attempt_index: int | None = None,
    ) -> InspectRunResult:
        """Return evidence for the active or latest step: paginated diff (live worktree by
        default, or recorded attempt at attempt_index), per-attempt diff metadata, pre-edit
        report and every gate result for the current assignment."""
        return await _call(
            lambda: coordinator.inspect_run(
                InspectRunRequest(
                    run_id=run_id,
                    page=page,
                    page_size=page_size,
                    attempt_index=attempt_index,
                )
            )
        )

    @server.tool(structured_output=True)
    async def stop_plan(run_id: str, reason: str = "user_requested") -> RunStatusResult:
        """Cancel inference and tests, keep verified commits and mark the run stopped."""
        return await _call(
            lambda: coordinator.stop_plan(StopPlanRequest(run_id=run_id, reason=reason))
        )

    @server.tool(structured_output=True)
    async def update_plan(
        run_id: str, expected_revision: int, remaining_steps: StepsArg, reason: str
    ) -> UpdatePlanResult:
        """Replace the unfinished steps of a paused run. Completed steps are immutable.

        Every step in `remaining_steps` follows the same rules (`>=1` source file in `writes`,
        exact `::` node IDs in `existing_tests`). Changing the active step's objective,
        instructions, writes or tests resets its attempts; renaming it or editing later steps
        does not.
        """
        return await _call(
            lambda: coordinator.update_plan(
                UpdatePlanRequest(
                    run_id=run_id,
                    expected_revision=expected_revision,
                    remaining_steps=remaining_steps,
                    reason=reason,
                )
            )
        )

    @server.tool(structured_output=True)
    async def resume_plan(
        run_id: str, expected_revision: int, extend_budget_s: int = 0
    ) -> RunStatusResult:
        """Recheck the checkpoint and continue a paused run at the given revision."""
        return await _call(
            lambda: coordinator.resume_plan(
                ResumePlanRequest(
                    run_id=run_id,
                    expected_revision=expected_revision,
                    extend_budget_s=extend_budget_s,
                )
            )
        )

    return server


def load_execution_plane(
    config: ProjectConfig,
) -> tuple[WorkspaceProtocol, VerifierProtocol, StepRunnerProtocol]:
    """Build the workspace, verifier and agent for the configured repository."""
    parts: list[Any] = []
    for module, name in (("workspace", "Workspace"), ("verifier", "Verifier"), ("agent", "Agent")):
        try:
            factory = getattr(importlib.import_module(f"specrail.{module}"), name)
        except (ImportError, AttributeError) as exc:
            raise SystemExit(f"SpecRail execution plane is unavailable: {exc}") from exc
        parts.append(factory(config))
    return (
        cast(WorkspaceProtocol, parts[0]),
        cast(VerifierProtocol, parts[1]),
        cast(StepRunnerProtocol, parts[2]),
    )


def main() -> None:
    configure_logging()
    try:
        config = load_config()
    except Exception as exc:
        raise SystemExit(f"SpecRail configuration error: {exc}") from exc
    workspace, verifier, runner = load_execution_plane(config)
    state_dir = default_state_dir()
    storage = Storage(state_dir / "specrail.sqlite3")
    coordinator = Coordinator(
        config,
        storage,
        workspace=workspace,
        verifier=verifier,
        runner=runner,
        state_dir=state_dir,
    )
    log.info("server_starting", project=config.project_name, state_dir=str(state_dir))
    try:
        build_server(coordinator).run("stdio")
    finally:
        storage.close()
