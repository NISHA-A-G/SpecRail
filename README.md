# SpecRail

SpecRail will turn a Claude Code `/spec` plan into a reviewable Git branch. A local model implements one testable step at a time. The harness owns file permissions, pytest verification and commits.

**Current milestone — shared foundation.** The installable package provides plan validation, typed execution interfaces, verification reports, project settings and schema export. The MCP entry point exits with a diagnostic until Dev A implements the server. The local agent, Docker verifier, Claude skill and Orders API fixture are upcoming work.

## Start developing

Install Git and uv on Linux. Run these commands in a fresh clone. Choose the branch assigned in the table below before running the checks.

```bash
git clone https://github.com/NISHA-A-G/SpecRail.git
cd SpecRail
git switch dev-a/control  # Dev B uses dev-b/execution
./scripts/check
```

The check installs Python 3.12 and locked dependencies through uv, checks the lockfile, runs Ruff and strict mypy, then executes pytest. Initial setup needs network access. No model, Docker daemon or credentials are required for the shared tests.

| Owner | Branch | First deliverable |
| --- | --- | --- |
| [Dev A · Control](docs/handoff.md#dev-a) | `dev-a/control` | Persist and drive a run with fake workspace, verifier and agent |
| [Dev B · Execution](docs/handoff.md#dev-b) | `dev-b/execution` | Qualify a real local endpoint on the disposable Orders API fixture |

Read the [handoff](docs/handoff.md), [product requirements](docs/Local_Coding_Agent.md) and [engineering blueprint](docs/development.md). Use the checked-in interfaces when examples in the blueprint differ.

## Explore the contract

```bash
uv run --frozen specrail export-schema
uv run --frozen python -c 'from pathlib import Path; from specrail.schemas import Plan; p = Plan.model_validate_json(Path("examples/plan.json").read_bytes()); print([s.id for s in p.steps])'
```

[The example](examples/plan.json) is a schema fixture with an illustrative commit and proposed Orders API interfaces. Replace the commit, verify selectors against the real project and complete acceptance coverage before submission.

For integration, copy [config.example.toml](config.example.toml) outside the **target** checkout, set the absolute repository path, image and endpoint, and point `SPECRAIL_CONFIG` to the copy. Supply credentials only via `SPECRAIL_INFERENCE__API_KEY`. Keep real project settings out of Git.
