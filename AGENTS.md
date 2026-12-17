# Working on SpecRail

These instructions apply to agents maintaining this repository. The [`/spec` skill](.claude/skills/spec/SKILL.md) guides the planner when a developer uses SpecRail on a target repository.

## Architecture freeze

Keep the existing Python 3.12 package, stdio MCP server, local worker, SQLite state, Git worktrees and Docker verification. Implement fixes in the module that owns the behavior. Preserve the CLI, tool payloads, stored runs and replay of older events. If a request requires changing one of these boundaries, explain the impact and get agreement on the architecture change first.

## Start a change

1. Run `git status --short` and preserve unrelated edits. Identify the observable behavior and the smallest test that proves it.
2. Use the [module and test map](docs/architecture.md#where-to-make-a-change) to find the owner. Read its callers, tests and relevant [protocols](src/specrail/protocols.py).
3. From the repository root, run `uv sync --frozen`. Use `uv run --frozen spec` to exercise this checkout. A globally installed `spec` may be a different build.
4. For a bug, reproduce it with a focused regression test. For a refactor, check the same behavior before and after. Keep fixes general across Python projects. Use the Orders API only as a fixture.

## Preserve these guarantees

- The planner defines behavior, write permissions and acceptance cases. The worker sees the active step and decides how to implement it. Keep future steps and tests out of its context.
- Validate plan paths and recheck resolved worktree targets. Preserve exclusions, protected files and per-step edit or create permissions. The worker has no unrestricted shell.
- Keep verification independent of model claims. Never weaken a test to obtain a pass. Commit only the candidate that passed verification. Leave merging to the developer.
- Preserve one active run per repository, including pauses. A retry of identical content under the same assignment must not cost another attempt. Recovery must reconcile pending commits before work resumes.
- Keep MCP stdout for JSON-RPC and `watch --raw` stdout for JSONL. Redact sensitive values before persistence. Use temporary state and disposable repositories in tests. Keep credentials, private logs and user worktrees out of commits.

## Verify and hand off

Run the relevant tests first, then `./scripts/check` for code changes. For Docker, snapshot or verifier changes, run the [container check](docs/architecture.md#verification) as well. Use `tests/conftest.py` for shared fixtures. The default suite needs no model credentials.

If the plan contract changes with approval, regenerate the schema using `uv run --frozen spec export-schema`. Review the generated diff with the planner skill and contract tests. Never hand-edit the generated JSON.

For documentation changes, check relative links and verify commands against the checkout. Finish with `git diff --check`. Report what changed, which checks ran, any skipped validation and any user-visible compatibility impact.
