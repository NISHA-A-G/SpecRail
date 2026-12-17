# SpecRail

**Turn a Claude Code request into a tested Git branch using a local coding model.**

Run `/spec` in a Python repository. Claude inspects the code, clarifies the behavior, and proposes a plan with file permissions and pytest acceptance cases. Once you approve it, SpecRail gives a local model one step at a time. It runs tests in Docker and commits each passing step in a separate Git worktree.

Your checkout stays on its original branch. You review the diff and decide whether to merge.

```text
/spec Add inclusive UTC date filters to order listings and CSV exports.
      Allow either date to be omitted. Reject reversed ranges.
      Preserve pagination and the existing CSV format.
```

[Quick start](#quick-start) · [Your own project](#use-your-own-project) · [Run controls](#run-controls) · [Development](#development)

## How a run works

1. **Plan.** Claude identifies callers, existing tests and missing coverage. Each step declares an observable outcome, exact files the agent may edit or create, and mandatory checks.
2. **Establish a baseline.** SpecRail validates the plan and creates a branch at the planned commit. It runs the full suite, then adds the current step's acceptance tests and checks the starting behavior.
3. **Implement.** The local model can search, read, edit, inspect the diff, request verification or report a blocker. It has no general shell tool. The harness protects tests and project configuration.
4. **Verify and commit.** SpecRail checks the changed files, runs the focused tests and checks for regressions. Failures go back to the same model for repair. A passing step produces a commit containing the source changes and new tests.
5. **Review.** The result is a local `specrail/…` branch. SpecRail never merges or pushes it automatically.

## Quick start

Use the bundled [Orders API](fixtures/orders_api/README.md) to try the workflow without changing an existing project. Run the commands below in the same Bash session.

### 1. Prepare the environment

You need Linux, Git with a commit identity, [uv](https://docs.astral.sh/uv/), ripgrep, Docker with a running daemon, and Claude Code. The harness uses Python 3.12. Your target project's Python version comes from its test image.

Start an OpenAI-compatible inference server separately. The model must support streaming Chat Completions and native tool calls. Have its base URL, exact model ID and usable context size ready.

```bash
git clone https://github.com/NISHA-A-G/SpecRail.git
cd SpecRail
uv sync --frozen
export SPECRAIL_HOME="$PWD"
export PATH="$SPECRAIL_HOME/.venv/bin:$PATH"
docker build -t specrail-orders-api-test:latest fixtures/orders_api
```

### 2. Create an isolated demo

The demo needs its own Git history. These commands export just the tracked fixture files into a fresh directory.

```bash
demo_root=$(mktemp -d)
target="$demo_root/orders_api"
mkdir "$target"
git archive HEAD:fixtures/orders_api | tar -x -C "$target"
git -C "$target" init -q -b main
git -C "$target" add .
git -C "$target" commit -qm "Orders API baseline"

export SPECRAIL_CONFIG="$demo_root/orders_api.toml"
specrail init-config "$target" --output "$SPECRAIL_CONFIG"
echo "$SPECRAIL_CONFIG"
```

Edit the printed TOML file. Set the three inference values to match your server. The following values are illustrative.

```toml
[inference]
base_url = "http://127.0.0.1:8080/v1"
model_id = "your-served-model-id"
context_window = 32768
```

If the endpoint requires a key, set `SPECRAIL_INFERENCE__API_KEY` in the environment that launches Claude Code. Keep credentials outside Git. Model-specific options such as reasoning effort belong in `inference.extra_body` only when supported by the server and model template.

```bash
specrail check-env --config "$SPECRAIL_CONFIG"
```

This checks Git, ripgrep, Docker, the image, the mounted Python import path and the model listing. To also exercise actual tool calls and edits, run the following optional check. It sends the bundled fixture to your configured model and uses a disposable repository.

```bash
specrail qualify --config "$SPECRAIL_CONFIG" --fixture "$SPECRAIL_HOME/fixtures/orders_api"
```

### 3. Connect Claude Code

Install the personal [planning skill](.claude/skills/spec/SKILL.md) once. The link keeps the skill and its generated schema together. If you already have a personal `/spec` skill, inspect it before replacing it.

```bash
mkdir -p "$HOME/.claude/skills"
ln -sT "$SPECRAIL_HOME/.claude/skills/spec" "$HOME/.claude/skills/spec"
```

Register the MCP server **from the target repository**. Local scope binds this configuration to that checkout. Keep the SpecRail installation at its current path.

```bash
cd "$target"
claude mcp add --scope local --transport stdio specrail \
  -e "SPECRAIL_CONFIG=$SPECRAIL_CONFIG" -- "$SPECRAIL_HOME/.venv/bin/specrail-mcp"
claude mcp get specrail
claude
```

Paste the example request at the top of this page as one `/spec` message. Review the proposed behavior, files and tests before confirming. Keep the session open while the worker runs. Ask Claude for status when you want an update.

### 4. Inspect the result

In a second terminal, open the target directory and use the branch name Claude reports.

```bash
git branch --list 'specrail/*'
read -r -p "Completed branch name > " branch
git log --oneline HEAD.."$branch"
git diff --stat HEAD..."$branch"
git diff HEAD..."$branch"
```

The demo and its configuration live in temporary storage. For ongoing work, use a persistent checkout and config as described below.

## Use your own project

Start with a clean, committed Python repository whose pytest suite passes without network access. Use the shell where you set up SpecRail.

```bash
target=/absolute/path/to/project
specrail init-config "$target" --name my_project
export SPECRAIL_CONFIG="$HOME/.config/specrail/projects/my_project.toml"
```

Review the generated settings against [config.example.toml](config.example.toml) before running `check-env` and repeating the local MCP registration in the new target.

| Setting | What to verify |
| --- | --- |
| `repo_path` | Absolute path to the same checkout you open in Claude Code |
| `allowed_source_roots` | Source directories in which a plan may grant individual file permissions |
| `protected_test_roots`, `protected_extra_paths` | Tests, fixtures and settings the worker must leave untouched |
| `docker.image` | Locally available image containing Python, pytest, plugins and project dependencies |
| `docker.python_import_paths`, `docker.verify_import_module` | Imports resolve to the mounted source, even if a package is already installed in the image |
| `inference` | An endpoint you trust with project content, a tool-capable model and its context limits |

SpecRail runs tests as a non-root user in a network-disabled container with a read-only project snapshot. Use trusted repositories and review generated tests as code. Claude can read project content during planning, and the configured inference server receives the active task and relevant source excerpts.

## Watch a run

Open a second terminal in the target repository with the same environment. You can start the watcher before launching `/spec`.

```bash
spec watch                 # Follow an active run or wait for one
spec watch --dashboard     # Live progress, tests and worker activity (also -d)
spec watch -d --last       # Review the latest dashboard and result
spec runs                  # List recent runs and their IDs
spec watch --last          # Replay the most recently updated run
spec watch 934c --diffs    # Replace 934c with a unique run ID prefix
```

The dashboard shows committed steps, elapsed time, the most recent test stage and reported token use. The context estimate describes the latest model request. On completion, both views summarize the last regression run and compare the starting and final commits, including tests. Run the printed `git diff` command in the target repository. File statistics require the local Git history.

Use the scrolling view for `--diffs`, `--verbose` or `--raw`. Redirecting the dashboard to a file also selects scrolling output.

The watcher prefers the current repository and can fall back to other repositories. Use `--config "$SPECRAIL_CONFIG"` to scope automatic selection to one project. Press **Ctrl+C** to detach while the worker continues. Use `--no-follow` to exit at a pause, `--verbose` for failure details, or `--raw` for JSONL on stdout. Older runs without event logs show only their recorded state. Event logs can contain private source code.

The `spec` and `spec-mcp` commands also work under their original names, `specrail` and `specrail-mcp`.

## Run controls

Ask Claude Code to use the following MCP tools. One run can reserve a repository at a time, including while paused.

| Tool | Purpose |
| --- | --- |
| `start_plan` | Validate and start the approved plan |
| `get_status` | Show progress, attempts, checkpoint and any pause summary |
| `inspect_run` | Retrieve the candidate diff and verification evidence |
| `update_plan` | Revise unfinished work while paused |
| `resume_plan` | Recheck the checkpoint and continue at the expected revision |
| `stop_plan` | End the run and retain completed commits |

By default, a step pauses after **three distinct failed candidates** or **15 minutes of active work**. Repeating an unchanged failed candidate costs no additional attempt. If the worker is blocked, inspect the evidence and correct the underlying issue. Use the latest revision when updating or resuming. A stopped run is terminal.

Run state, worktrees and diagnostic files live under `$XDG_STATE_HOME/specrail`, defaulting to `~/.local/state/specrail`. Keep these files private because diffs and logs can contain source code.

## Development

Start with the [maintenance guide](docs/architecture.md) for the module map, request lifecycle and focused test commands. [GitHub Actions](.github/workflows/check.yml) runs the Docker-enabled checks on pull requests and pushes to main.

Run these commands from the SpecRail checkout. The default suite uses test doubles for inference and Docker. The optional Docker test requires the Orders API image from step 1.

```bash
./scripts/check
SPECRAIL_DOCKER_TESTS=1 ./scripts/check
```

The [check script](scripts/check) verifies the lockfile, installs the locked environment, and runs Ruff, strict mypy and pytest. After changing the [plan models](src/specrail/schemas.py), regenerate the [skill schema](.claude/skills/spec/plan_schema.json) with `uv run --frozen specrail export-schema`.

- [Example plan](examples/plan.json) illustrates the JSON structure. Its commit and selectors are illustrative.
- [Component interfaces](src/specrail/protocols.py) define how the coordinator, workspace, verifier and agent interact.
- [Product specification](docs/Local_Coding_Agent.md) and [engineering blueprint](docs/development.md) record the design and original build plan.
