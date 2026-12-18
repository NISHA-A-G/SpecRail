# SpecRail architecture

SpecRail turns an approved change to a Python project into a tested Git branch. The architecture is frozen. The [README](../README.md) covers installation and operation. [AGENTS.md](../AGENTS.md) describes how to change the implementation.

## Where to make a change

All module paths below are relative to [src/specrail](../src/specrail). Run the matching tests from the repository root with `uv run --frozen pytest -q tests/<file>`.

| Behavior | Start here | Test files |
| --- | --- | --- |
| Planner instructions, plan validation and MCP payloads | [Planner skill](../.claude/skills/spec/SKILL.md), `schemas.py`, `config.py`, `mcp_server.py` | `test_contracts.py`, `test_schemas.py` |
| Run lifecycle, cancellation, revisions and restart | `coordinator.py`, `recovery.py` | `test_storage_coordinator.py` |
| SQLite transactions, locks, row decoding and schema | `storage.py`, `records.py` | `test_storage_coordinator.py` |
| Worker prompts, context and model requests | `agent.py`, `inference.py` | `test_agent_tools.py` |
| Tool behavior, path validation and access checks | `tools.py`, `paths.py`, `permissions.py`, `workspace.py` | `test_agent_tools.py`, `test_workspace_verifier.py` |
| Attempt accounting, test decisions and container execution | `step_control.py`, `verifier.py`, `docker_runner.py`, `_harness_reporter.py` | `test_storage_coordinator.py`, `test_workspace_verifier.py` |
| CLI commands, environment checks and qualification | `cli.py`, `qualification.py` | `test_events_watch.py`, `test_agent_tools.py` |
| Event storage, run selection and terminal output | `events.py`, `run_history.py`, `watch.py`, `render.py`, `dashboard.py` | `test_events_watch.py`, `test_dashboard.py` |

Use [protocols.py](../src/specrail/protocols.py) for the interfaces between the coordinator, step runner, verifier and workspace. The [example plan](../examples/plan.json) illustrates the request shape. Its base commit and selectors are examples.

## From request to branch

1. **Plan.** The developer approves the behavior, allowed source paths and pytest cases. The planner sends a versioned plan through `start_plan`. The server validates the payload and checks paths against trusted project configuration and the repository.
2. **Prepare.** The coordinator reserves the repository and creates a worktree at the planned commit. It establishes a passing baseline. At each step it checks edit and create targets against the current checkpoint, materializes that step's new tests and records protected file hashes.
3. **Implement.** The local model receives the goal, shared facts, accepted work and the current step. It can search, read, edit, inspect a diff, request verification or report a blocker. Within a run, its conversation continues across steps and pauses (keeping future steps and tests absent until active), so working context and inference prefix cache carry forward. File access is checked on resolved targets inside the worktree.
4. **Verify.** Step control looks up the assignment and candidate hashes. A no-op or unchanged retry consumes no additional attempt. The verifier checks scope, syntax and protected files, then runs focused tests, the regression suite and any configured `docker.check_commands` on a disposable snapshot. The runner controls all container commands. The container has no network access.
5. **Commit.** The coordinator requires a persisted pass, checks the candidate hash again and stages the source changes and new tests. It records the expected Git tree and parent before committing. Each completed step advances the checkpoint. The developer reviews the resulting branch.

## Pauses and recovery

A run starts in `preparing` and enters `running` once the baseline is ready. A paused run retains its reservation. The planner inspects the evidence, revises unfinished work if needed and resumes with the latest expected revision. Resuming returns the run to `preparing`. Both `succeeded` and `stopped` are terminal. See [allowed transitions](../src/specrail/schemas.py) and [run controls](../README.md#run-controls).

Changing a step ID or its references leaves its assignment hash unchanged. Reordering write permissions, new test modules or existing selectors also preserves that hash. This prevents cosmetic edits from resetting the failure budget.

After an interruption, recovery compares the pending commit with the worktree. A matching tree and parent allow it to record the commit once. If HEAD still points to the parent, it clears the pending record. Unexplained changes trigger a pause for inspection. Restarting the server does not restart inference.

## Run history and terminal output

State lives in `$XDG_STATE_HOME/specrail`, defaulting to `~/.local/state/specrail`.

| Location | Purpose |
| --- | --- |
| `specrail.sqlite3` | Run state, revisions, checkpoints, attempts and usage |
| `runs/<run_id>/events.jsonl` | Redacted events for live viewing and replay |
| `runs/<run_id>/attempts/` | Verification evidence and diffs |
| `worktrees/<run_id>/` | Isolated working copy for a run |
| `locks/` | Per-repository ownership |

The watcher reads SQLite for state and follows complete JSONL records for activity. Missing event history can still yield a recorded run state. The final summary compares the starting and final commits in the target repository. File statistics require both commits to remain available locally.

Use a temporary `XDG_STATE_HOME` for manual experiments. The MCP server and watcher must share that value. Logs and diffs may contain private source code even after redaction.

## Verification

Use Linux, Git and uv. From the repository root, run the default checks without a model endpoint or Docker daemon.

```bash
uv python install 3.12
./scripts/check
uv run --frozen spec --help
```

For the real container test, start Docker and run the same checks as [CI](../.github/workflows/check.yml).

```bash
docker build -t specrail-orders-api-test:latest fixtures/orders_api
SPECRAIL_DOCKER_TESTS=1 ./scripts/check
```

The [check script](../scripts/check) verifies the lockfile, syncs dependencies and runs Ruff, strict mypy and pytest. To test a configured model, follow the [isolated Orders API walkthrough](../README.md#quick-start). The `qualify` command sends fixture code to that endpoint.
