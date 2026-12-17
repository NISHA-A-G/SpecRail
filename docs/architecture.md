# Maintaining SpecRail

## Start here

From a fresh checkout, install Git and uv. Use Python 3.12 for the harness. The default suite runs without a model endpoint, credentials or a Docker daemon.

```bash
uv python install 3.12
./scripts/check
uv run --frozen spec --help
```

For the container integration test, start Docker and run the same checks as [CI](../.github/workflows/check.yml).

```bash
docker build -t specrail-orders-api-test:latest fixtures/orders_api
SPECRAIL_DOCKER_TESTS=1 ./scripts/check
```

Follow the [project walkthrough](../README.md#quick-start) for a real model run. Use a disposable repository. Keep configuration and run evidence outside the checkout.

## Trace a request

1. The [planner skill](../.claude/skills/spec/SKILL.md) sends an approved plan through the [MCP server](../src/specrail/mcp_server.py). [Schemas](../src/specrail/schemas.py) define the wire format. Reserve stdout for MCP messages.
2. The [coordinator](../src/specrail/coordinator.py) owns the repository lock, run lifecycle and worker cancellation. It validates the plan, establishes the baseline and materializes the current step's tests.
3. The [agent](../src/specrail/agent.py) calls the local model. The [dispatcher](../src/specrail/tools.py) validates each tool request. [File permissions](../src/specrail/permissions.py) enforce access inside the worktree. The [workspace](../src/specrail/workspace.py) manages Git operations, snapshots of protected files and candidate hashes.
4. [Step control](../src/specrail/step_control.py) looks up previous attempts by assignment and candidate hash. The [verifier](../src/specrail/verifier.py) decides whether the candidate passes. The [Docker runner](../src/specrail/docker_runner.py) builds disposable snapshots and executes fixed test commands. A repeated candidate must not consume another attempt.
5. The coordinator checks the passing evidence before committing. [Storage](../src/specrail/storage.py) owns transactions and writes. [Records](../src/specrail/records.py) defines the SQLite schema and decodes rows. [Recovery](../src/specrail/recovery.py) reconciles pending commits against the worktree on restart. Restarting the server must never silently resume inference.

## Trace a watch session

The [CLI](../src/specrail/cli.py) delegates model qualification to [qualification.py](../src/specrail/qualification.py). For watch sessions, [run history](../src/specrail/run_history.py) reads SQLite in read-only mode. [Watch](../src/specrail/watch.py) follows complete JSONL records and manages terminal cleanup. The [renderer](../src/specrail/render.py) prints scrolling logs or JSONL, while the [dashboard](../src/specrail/dashboard.py) maintains a bounded activity list and calculates the final Git diff statistics.

Keep event redaction and sequencing in [events.py](../src/specrail/events.py). Older logs may lack newer fields. Test both replay and streaming, and keep human notices out of raw stdout.

## Choose a focused test

| Change | Run with `uv run --frozen pytest -q` |
| --- | --- |
| Plan validation, contracts and generated schema | `tests/test_contracts.py tests/test_schemas.py` |
| Permissions, worker and inference | `tests/test_agent_tools.py` |
| Git workspace or Docker verification | `tests/test_workspace_verifier.py` |
| Recovery, transactions and attempts | `tests/test_storage_coordinator.py` |
| Event output, replay or terminal UI | `tests/test_events_watch.py tests/test_dashboard.py` |

Run `uv run --frozen spec export-schema` after changing plan models. Review the generated diff alongside the planner instructions. Run the full checks before merging.
