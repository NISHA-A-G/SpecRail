# Two-developer handoff

Both branches start at the same shared commit. Run `./scripts/check` after switching branches. Keep the shared checks independent of Docker and inference. Put real service tests behind explicit opt-in settings and report their results separately.

## Dev A

Work on `dev-a/control`. Own `src/specrail/{logging_config,storage,coordinator,mcp_server}.py`, `.mcp.json`, the Claude skill instructions, `tests/test_schemas.py` and `tests/test_storage_coordinator.py`.

1. Create temporary SQLite databases with the tables in development §6, WAL, explicit transactions and a per-repository file lock. Test idempotent start and competing starts, including paused reservations.
2. Drive the state transitions in `schemas.py` with protocol fakes. Implement `StepControlProtocol` bound to the active run. Persist attempts, usage and candidate evidence before returning to the agent. Exercise duplicate candidates and a third failure without Docker.
3. Expose start and status through the official MCP SDK. Load trusted settings once at startup. Keep stdout for MCP only. Add the planning skill, remaining four tools and restart recovery according to §§7–8.

**First integration test** — start a valid plan through MCP, check status while the worker runs, and produce one verified commit using B's implementations. Check that an invalid plan invokes no inference.

## Dev B

Work on `dev-b/execution`. Own `src/specrail/{inference,tools,agent,workspace,verifier,_harness_reporter,cli}.py`, `fixtures/orders_api/`, `evals/`, `tests/test_agent_tools.py` and `tests/test_workspace_verifier.py`. Keep the existing schema export command.

1. Build the Orders API fixture from development §11.2 with a passing baseline. For Git integration copy it into a temporary standalone repository and commit it there. Keep hidden evaluation cases outside the agent workspace.
2. Implement the pytest reporter, disposable snapshot runner, path checks, tool dispatcher and agent. Use an in-memory step control for qualification. Confirm the actual imported module comes from mounted source.
3. Implement the workspace and verifier protocols. Provide `Workspace(config)`, `Verifier(config)` and `Agent(config)` in their respective modules for A's composition root. Add `check-env` and `qualify`. Record exact endpoint settings, usage and failures.

**First integration test** — discover a caller, edit two authorized files, recover from a failed assertion, pass Docker pytest and demonstrate that protected files cannot be edited. Use a prepared non-root image, Git, Docker, ripgrep and an externally managed OpenAI-compatible endpoint.

## Shared interface decisions

- Freeze `pyproject.toml`, `uv.lock`, `.python-version`, package markers, `config.py`, `paths.py`, `schemas.py`, `protocols.py`, the generated schema, sample config and plan, shared tests and QA script. Changes go through a small standalone PR to main first. Regenerate the schema with `uv run --frozen specrail export-schema`.
- Parse JSON with `Plan.model_validate_json` so strict tuple and enum fields accept JSON arrays and strings. For decoded MCP payloads use a JSON round trip. Then call `config.check_plan_paths(plan)`. A owns repository checks at submission and step entry. B rechecks resolved paths, symlinks, file types, protected files and secrets on every operation. Lexical checks alone cannot authorize filesystem access.
- The runner receives only the goal, shared facts, current step and accepted summary. This replaces the full plan argument in §2.2 to prevent exposing future tests. The injected control keeps the conversation alive during retries. Record usage each turn. On `verify`, A computes the candidate hash, checks the cache, calls B's gate and persists the result. Return `no_change` without charging an attempt. Set `pause_reason` on the third failure or an infrastructure pause. B must stop inference immediately on pause or pass.
- B reports every phase for each collected case. A passing gate requires all mandatory cases, including **every** new case. Supply the full regression report unless focused checks covered the entire suite. B validates coverage, regression history, protected hashes and source bytes. A alone authorizes commits from a persisted passing result for the same candidate. Never commit on the agent's summary.
- `compute_candidate_hash` returns digest and changed source paths. `inspect_head_tree_and_parent` returns HEAD commit, tree and parent in that order. A persists the expected tree and parent before invoking B's commit method. Verify the staged content matches the tested bytes. Never discard unexplained changes.
- Cache attempts by run, active assignment and candidate. Preserve history across a step rename by maintaining stable internal identity or migrating the stored key. `Step.assignment_hash()` ignores IDs, references and ordering of permission/test lists. A later-step revision cannot grant extra attempts.

## Integration rhythm

Open separate PRs into `main` daily. After each merge fetch and rebase remaining work on `origin/main` before integration. Pair on `tests/test_release_checks.py` on day four. Follow development §12 for daily acceptance criteria. Keep `main` passing and record unverified model or Docker behavior explicitly.

Shared fixtures in `tests/conftest.py` supply `sample_plan`, `sample_step`, `config_file` and `project_config`. The temporary repo directory starts empty. Each test owns its Git setup.
