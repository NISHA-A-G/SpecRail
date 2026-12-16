# SpecRail engineering blueprint

**Companion to:** `Local_Coding_Agent.md` (Product & Engineering Specification)

**Target Runtime:** Python 3.12 · Linux host with Docker & a configured OpenAI-compatible inference endpoint

**Verified Tech Stack Date:** December 16, 2026

This document records the original two-developer build plan. Some examples and proposed commands differ from the shipped version. See the [README](../README.md) for installation and the [CLI](../src/specrail/cli.py) for available commands.

## Current interface notes

- [Schemas](../src/specrail/schemas.py) define the plan and MCP payloads. Parse plans with `Plan.model_validate_json`, then apply `ProjectConfig.check_plan_paths`. Repository checks at submission and step entry complement resolved-path checks on each workspace operation.
- [Protocols](../src/specrail/protocols.py) supersede the sketch in §2.2. The runner receives the goal, shared facts, active step and accepted summary. Future steps stay out of the conversation. The coordinator supplies a step control for usage reporting and verification.
- The coordinator identifies candidates by assignment and changed source content. A no-op costs no attempt. Renaming a step or revising later work leaves the active attempt count intact. The agent stops inference when verification passes or requests a pause.
- Every mandatory case must pass, including every case from each new module. The coordinator authorizes a commit only for a verified candidate and records its expected tree and parent before committing. Recovery compares the HEAD commit, tree and parent returned by `inspect_head_tree_and_parent`.
- Keep shared contract changes in a focused PR and regenerate the planner schema after plan changes. [Shared test fixtures](../tests/conftest.py) provide sample plans and configuration. Each test owns its temporary Git setup.

## 1. Architecture & "Don't Reinvent the Wheel" Tech Stack

The entire harness ships as **one installable Python 3.12 package (`specrail`)** running in **one local process** (stdio MCP server + one `anyio` background worker). The inference server is managed externally and supplied purely via connection settings in `config.toml`; only short-lived Docker verification containers are spawned by the harness.

### 1.1 Approved Dependencies (Verified December 2026)

| Concern | Package / Binary | Pinned Constraint | Why We Use It |
| ----- | ----- | ----- | ----- |
| Build & env management | `uv` / `uv_build` | `uv_build>=0.13.15,<0.14` | Zero-boilerplate `src/` discovery, fast deterministic `uv.lock`, native Python 3.12 management |
| MCP stdio server | `mcp` (official SDK v2) | `mcp>=2.3.0,<3` | `MCPServer` (renamed from `FastMCP` in v2), native Pydantic v2 JSON Schema 2020-12, `structured_output=True`, `lifespan` + `anyio` cancellation, hardened stdio fd isolation |
| Schema validation | `pydantic` | `pydantic>=2.14,<3` | Strict v2 models (`ConfigDict(strict=True, extra="forbid", frozen=True)`), single source of truth for MCP schemas and skill reference |
| External config | `pydantic-settings` | `pydantic-settings>=2.16,<3` | Loads trusted TOML/JSON project config outside the repo checkout with strict key checking |
| Inference client | `openai` + `httpx` | `openai>=3.69,<4`, `httpx>=0.29,<0.30` | `AsyncOpenAI` pointed at the configured OpenAI-compatible `/v1/chat/completions` endpoint; streaming cancellation tears down the socket immediately |
| Transient HTTP retries | `tenacity` | `tenacity>=9.2,<10` | Clean async exponential backoff + jitter strictly for transient transport errors (never `4xx` or schema errors) |
| Repo search & ignore rules | `ripgrep` (`rg` >= 16.0) + `pathspec` | `pathspec>=1.1,<2` | `rg --json` / `rg --files` handles nested `.gitignore`, binary skipping, and line offsets natively in Rust; `pathspec` provides pure-Python path guards and fallback |
| Cross-process repo lock | `filelock` | `filelock>=4.6.1,<5` | Kernel-enforced `flock`/`LockFileEx` released automatically on crash; `>=4.2.1` mandatory for CVE-2026-112909 fix |
| Structured logging | `structlog` | `structlog>=26.1,<27` | Structured JSON/console logs bound strictly to `sys.stderr` so MCP `stdout` JSON-RPC is never corrupted |
| Setup & eval CLI | `typer` | `typer>=0.29.3,<0.30` | Pydantic v2 native CLI (`specrail init-config`, `qualify`, `export-schema`, `eval`) |
| Persistence | stdlib `sqlite3` | Python 3.12 stdlib | Zero-dependency WAL-mode SQLite for single-process durability; sub-ms local writes |
| Diffs & atomic writes | stdlib `difflib`, `tempfile`, `os.replace` | Python 3.12 stdlib | Exact unified diffs and atomic same-directory temp-and-replace writes |
| Docker & Git execution | `asyncio.create_subprocess_exec` | Python 3.12 stdlib | Native non-blocking subprocesses with 1:1 CLI flag parity and deterministic cancellation |
| Dev / QA tooling | `ruff`, `mypy`, `pytest`, `pytest-asyncio` | `ruff>=0.17,<0.18`, `mypy>=2.4,<3`, `pytest>=9.2,<10`, `pytest-asyncio>=1.5,<2` | Strict linting (including `T20` banning `print()`), `mypy --strict` + `pydantic.mypy`, and async tests |

### 1.2 Explicitly Excluded Libraries (Do NOT Introduce)

| Excluded Tool / Library | Reason to Skip | Use Instead |
| ----- | ----- | ----- |
| `mcp.server.fastmcp.FastMCP` | Removed/renamed in `mcp` v2.0.0; raises `ImportError` | `from mcp.server import MCPServer` |
| `docker` Python SDK (`7.2.0`) | Synchronous (`requests`-based); blocks `asyncio` loop unless wrapped in threads | `asyncio.create_subprocess_exec("docker", ...)` |
| `pytest-json-report` (`1.5.0`) | Unmaintained since March 2022; requires installation inside every target project Docker image (fails under `--network=none`) | Bundled 55-line `_harness_reporter.py` mounted read-only via `PYTHONPATH` + `-p` |
| `GitPython` (`3.2.1`) / `pygit2` (`1.21.0`) | Synchronous; weak/incomplete `git worktree` CLI parity | Thin async `git` CLI wrapper (`GIT_TERMINAL_PROMPT=0`, `--no-optional-locks`) |
| `aiosqlite` (`0.22.1`) | Unnecessary background-thread wrapper for a single-process local harness | Stdlib `sqlite3` in WAL mode (offload rare heavy queries via `asyncio.to_thread`) |
| `transitions` / `python-statemachine` | Magic callbacks, poor `mypy --strict` support, awkward SQLite persistence | Stdlib `enum.StrEnum` + explicit `ALLOWED_TRANSITIONS` dictionary |
| LangChain / CrewAI / AutoGen / vector DBs | Heavy abstractions that obscure tool validation, context compaction, and token accounting | Direct 150-line `AsyncOpenAI` tool loop |
| `tiktoken` | Model-specific BPE vocabularies diverge across endpoints and add unnecessary dependency overhead | Standard `usage.prompt_tokens` from `stream_options={"include_usage": True}` + conservative char-ratio fallback |

## 2. Repository Layout & 2-Developer Zero-Conflict Workflow

Use a standard `src/` layout split strictly along the **Control Plane (Dev A)** vs. **Execution Plane (Dev B)** boundary. After freezing the shared contract in Hour 1 of Day 1, the two developers never touch the same file.

```text
specrail/
├── pyproject.toml                      # [Shared Contract — Frozen Day 1 Hr 1]
├── .python-version                     # [Shared Contract] 3.12
├── uv.lock                             # [Shared Contract]
├── .mcp.json                           # [Dev A] Project-scoped Claude Code MCP registration
├── .claude/
│   └── skills/
│       └── spec/
│           ├── SKILL.md                # [Dev A] /spec planning skill
│           └── plan_schema.json        # [Dev A] Auto-generated via `specrail export-schema`
├── src/
│   └── specrail/
│       ├── __init__.py                 # [Shared Contract]
│       ├── py.typed                    # [Shared Contract] PEP 561 marker
│       ├── config.py                   # [Shared Contract — Frozen Day 1 Hr 1] External project TOML config
│       ├── schemas.py                  # [Shared Contract — Frozen Day 1 Hr 1] Strict Pydantic v2 Plan, Step & MCP DTOs
│       ├── protocols.py                # [Shared Contract — Frozen Day 1 Hr 1] Seam interfaces between Dev A & Dev B
│       ├── logging_config.py           # [Dev A] stderr-only structlog setup
│       ├── storage.py                  # [Dev A] SQLite WAL persistence + filelock
│       ├── coordinator.py              # [Dev A] RunState machine, budgets, revision & reconciliation
│       ├── mcp_server.py               # [Dev A] MCPServer stdio entrypoint + 6 tools + lifespan worker
│       ├── inference.py                # [Dev B] AsyncOpenAI client, streaming cancellation, usage tracking
│       ├── tools.py                    # [Dev B] search, read, edit, diff, verify, blocked + path guards
│       ├── agent.py                    # [Dev B] local agent loop + context compaction (implements StepRunnerProtocol)
│       ├── workspace.py                # [Dev B] async git worktree, status, diff, write-tree commit (WorkspaceProtocol)
│       ├── verifier.py                 # [Dev B] hardened Docker runner, snapshotter, 4-stage gate (VerifierProtocol)
│       ├── _harness_reporter.py        # [Dev B] zero-dep pytest -p plugin mounted RO into containers
│       └── cli.py                      # [Dev B] typer CLI (init-config, check-env, qualify, eval, export-schema)
├── fixtures/
│   └── orders_api/                     # [Dev B] Day 1 shared Python fixture (Orders API + CSV + Dockerfile)
│       ├── Dockerfile
│       ├── pyproject.toml
│       ├── src/orders_api/
│       └── tests/
├── evals/                              # [Dev B] Independent hidden evaluation tests & benchmark runner
│   ├── tasks/
│   └── runner.py
└── tests/                              # Unit + integration + release-check test suite
    ├── conftest.py                     # [Shared Contract]
    ├── test_schemas.py                 # [Dev A]
    ├── test_storage_coordinator.py     # [Dev A] Tests coordinator + MCP using in-memory Protocol fakes
    ├── test_agent_tools.py             # [Dev B]
    ├── test_workspace_verifier.py      # [Dev B]
    └── test_release_checks.py          # [Paired — Day 4] End-to-end release verification suite
```

### 2.1 Zero-Conflict Git & Sync Rules

1. **Hour 1 Contract Freeze (Pair on `main`):** Both developers pair for 60 minutes on Day 1 morning to commit `pyproject.toml`, `schemas.py`, `config.py`, and `protocols.py` to `main`.
2. **Strict File Ownership:** Dev A works on `dev-a/control` and edits only `[Dev A]` files. Dev B works on `dev-b/execution` and edits only `[Dev B]` files.
3. **Contract-Change Protocol:** If either developer needs a new field or method in `schemas.py`, `config.py`, or `protocols.py`, open a tiny standalone PR to `main` (contract-only, no feature code), merge immediately, and have both rebase.
4. **Independent Testing Without Blocking:**
   * **Dev A** tests all 6 MCP tools, SQLite persistence, locks, pauses, revisions, and crash recovery using lightweight in-memory fakes of `WorkspaceProtocol`, `VerifierProtocol`, and `StepRunnerProtocol`—zero Docker or LLM required.
   * **Dev B** drives `agent.py`, `workspace.py`, and `verifier.py` directly via `specrail qualify` against `fixtures/orders_api`—zero MCP or SQLite required.
5. **Daily EOD Merge:** Merge both branches into `main` at the end of each day and run the full QA gate (`ruff`, `mypy`, `pytest`).

### 2.2 Seam Interfaces (`src/specrail/protocols.py`)

Freeze these three protocols in Day 1 Hour 1 so `coordinator.py` (Dev A) depends only on typed interfaces, and `workspace.py`, `verifier.py`, and `agent.py` (Dev B) implement them directly:

```python
from __future__ import annotations

from pathlib import Path
from typing import Protocol

from specrail.schemas import (
    GateResult,
    Plan,
    Step,
    StepExecutionOutcome,
    VerificationReport,
)


class WorkspaceProtocol(Protocol):
    async def verify_clean_checkout(self, repo_path: Path) -> list[str]: ...
    async def create_worktree(self, repo_path: Path, base_commit: str, branch: str, dest: Path) -> Path: ...
    async def materialize_new_tests(self, worktree: Path, step: Step) -> dict[str, str]: ...
    async def snapshot_protected_hashes(self, worktree: Path) -> dict[str, str]: ...
    async def compute_candidate_hash(self, worktree: Path, allowed_paths: tuple[str, ...]) -> tuple[str, list[str]]: ...
    async def get_diff(self, worktree: Path, base_commit: str, path: str | None = None) -> str: ...
    async def reset_to_commit(self, worktree: Path, commit_sha: str) -> None: ...
    async def stage_and_write_tree(self, worktree: Path, paths: list[str]) -> str: ...
    async def commit_staged(self, worktree: Path, message: str) -> str: ...
    async def inspect_head_tree_and_parent(self, worktree: Path) -> tuple[str, str, str]: ...
    async def remove_worktree(self, repo_path: Path, worktree: Path) -> None: ...


class VerifierProtocol(Protocol):
    async def run_baseline(self, worktree: Path) -> VerificationReport: ...
    async def run_pre_edit(self, worktree: Path, step: Step) -> VerificationReport: ...
    async def run_gate(
        self,
        worktree: Path,
        step: Step,
        protected_hashes: dict[str, str],
        baseline_passed: frozenset[str],
        accepted_mandatory: frozenset[str],
        last_checkpoint_commit: str,
    ) -> GateResult: ...
    async def kill_active_container(self) -> None: ...


class StepRunnerProtocol(Protocol):
    async def run_step(
        self,
        run_id: str,
        plan: Plan,
        step: Step,
        worktree: Path,
        accepted_summary: str,
        pre_edit_report: VerificationReport,
        remaining_budget_s: float,
    ) -> StepExecutionOutcome: ...
```

## 3. Canonical `pyproject.toml` & Coding Standards

### 3.1 `pyproject.toml`

```toml
[build-system]
requires = ["uv_build>=0.13.15,<0.14"]
build-backend = "uv_build"

[project]
name = "specrail"
version = "0.1.0"
description = "Typed-plan local coding harness for Python repositories"
requires-python = ">=3.12,<3.13"
dependencies = [
    "filelock>=4.6.1,<5",
    "httpx>=0.29,<0.30",
    "mcp>=2.3.0,<3",
    "openai>=3.69,<4",
    "pathspec>=1.1,<2",
    "pydantic>=2.14,<3",
    "pydantic-settings>=2.16,<3",
    "structlog>=26.1,<27",
    "tenacity>=9.2,<10",
    "typer>=0.29.3,<0.30",
]

[project.scripts]
specrail = "specrail.cli:app"
specrail-mcp = "specrail.mcp_server:main"

[dependency-groups]
dev = [
    "mypy>=2.4,<3",
    "pytest>=9.2,<10",
    "pytest-asyncio>=1.5,<2",
    "ruff>=0.17,<0.18",
]

[tool.ruff]
target-version = "py312"
line-length = 100
src = ["src", "tests"]

[tool.ruff.lint]
select = ["E", "W", "F", "I", "UP", "B", "SIM", "ASYNC", "RUF", "T20"]
ignore = ["E501"]

[tool.ruff.lint.per-file-ignores]
"tests/**/*.py" = ["T20"]
"src/specrail/_harness_reporter.py" = ["T20"]
"src/specrail/cli.py" = ["T20"]

[tool.ruff.format]
quote-style = "double"
indent-style = "space"

[tool.mypy]
python_version = "3.12"
strict = true
plugins = ["pydantic.mypy"]
mypy_path = "src"
warn_unreachable = true

[tool.pydantic-mypy]
init_forbid_extra = true
init_typed = true
warn_required_dynamic_aliases = true

[tool.pytest.ini_options]
testpaths = ["tests"]
addopts = ["-ra", "--strict-markers", "--strict-config"]
asyncio_mode = "auto"
asyncio_default_fixture_loop_scope = "function"
asyncio_default_test_loop_scope = "function"
```

### 3.2 Mandatory Engineering & Code Quality Rules

1. **Zero `stdout` contamination:** The MCP server communicates exclusively over `stdin`/`stdout`. Ruff rule `T20` bans `print()` across `src/specrail/` (except CLI and the isolated pytest reporter). All runtime logging goes to `sys.stderr` via `structlog`.

2. **Strict static typing:** Every module must pass `uv run mypy src tests` under `strict = true` with zero `# type: ignore` except where explicitly justified with an error code.

3. **Never swallow cancellation:** Any `except BaseException:` or `except asyncio.CancelledError:` block must perform shielded cleanup (`asyncio.shield(...)` or `anyio.move_on_after(5, shield=True)`) and **always re-raise `CancelledError`**.

4. **Atomic file writes:** Every state, log, or edited source file write uses a same-directory temp file (`tempfile.NamedTemporaryFile(dir=target.parent, delete=False)`), `flush()`, `os.fsync()`, and `os.replace(tmp, target)`, unlinking the temp file on any exception.

5. **Path security invariant:** Never construct paths by string concatenation. Always resolve with `Path.resolve()` and enforce `resolved.is_relative_to(root_resolved)` before any read or write. Reject symlinks escaping the repository root.

6. **Standard QA gate before every commit:**

   ```bash
   uv sync --frozen
   uv run ruff check . && uv run ruff format --check .
   uv run mypy src tests
   uv run pytest
   ```

### 3.3 `logging_config.py` (Canonical Stderr Setup — Dev A)

```python
from __future__ import annotations

import logging
import sys
import structlog


def configure_logging(*, json_logs: bool = True, level: int = logging.INFO) -> None:
    logging.basicConfig(stream=sys.stderr, level=level, format="%(message)s", force=True)
    renderer: structlog.types.Processor = (
        structlog.processors.JSONRenderer()
        if json_logs
        else structlog.dev.ConsoleRenderer(colors=sys.stderr.isatty())
    )
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
            renderer,
        ],
        wrapper_class=structlog.make_filtering_bound_logger(level),
        logger_factory=structlog.PrintLoggerFactory(file=sys.stderr),
        cache_logger_on_first_use=True,
    )
```

## 4. Trusted External Project Configuration (`config.py` — Shared Contract)

Per `Local_Coding_Agent.md` Section 3, project configuration lives **outside the repository checkout** (default `~/.config/specrail/projects/<project_name>.toml` or explicit `SPECRAIL_CONFIG` env var). A submitted plan can never override the Docker image, inference connection, source/test roots, or timeouts.

### 4.1 Schema & Environment Rules

* Do **not** set `strict=True` on `BaseSettings` (env vars arrive as strings); keep `extra="forbid", frozen=True` on `BaseSettings` and validate nested TOML structures strictly.

* Runtime state (SQLite DB, locks, worktrees, bounded logs) lives in `~/.local/state/specrail/` created with `0o700` permissions.

* All inference connection and decoding parameters live solely under `[inference]` in `config.toml`; the harness never starts, manages, or assumes a specific inference server binary.

```toml
# Example: ~/.config/specrail/projects/orders_api.toml
project_name = "orders_api"
repo_path = "/home/dev/work/orders_api"
allowed_source_roots = ["src/orders_api"]
protected_test_roots = ["tests"]
protected_extra_paths = ["pyproject.toml", "pytest.ini", "conftest.py"]

[docker]
image = "specrail-orders-api-test:latest"
workdir = "/workspace"
python_import_paths = ["src"]           # Verified during setup so mounted source is imported, not a wheel
verify_import_module = "orders_api"     # Must resolve inside /workspace/src
container_user = "65534:65534"          # Non-root UID:GID
cpus = 2.0
memory = "2g"
pids_limit = 256
tmpfs_size = "256m"
test_timeout_s = 120                    # Start at 120s; raise if measured baseline requires more

[inference]
base_url = "http://127.0.0.1:8080/v1"   # Supplied by user for their running OpenAI-compatible endpoint
api_key = "EMPTY"                       # Optional; override via SPECRAIL_INFERENCE__API_KEY if needed
model_id = "your-configured-model"
context_window = 32768                  # Usable context capacity configured for the endpoint
max_output_tokens = 4096
request_timeout_s = 300                 # 5-minute inference timeout
temperature = 1.0                       # Optional; omitted from request if unset
top_p = 1.0                             # Optional; omitted from request if unset
extra_body = {}                         # Optional endpoint/model-specific fields passed verbatim

[budgets]
max_failed_attempts = 3
step_active_budget_s = 900              # 15-minute active-time budget per step revision
max_tool_turns_without_edit = 25        # Guard against unproductive exploration loops
```

## 5. Strict Pydantic v2 Domain & MCP Schemas (`schemas.py` — Shared Contract)

`schemas.py` is the single source of truth. Both the MCP server tool definitions and `.claude/skills/spec/plan_schema.json` are generated directly from `Plan.model_json_schema()`.

### 5.1 Plan Contract Models

Every plan model uses `model_config = ConfigDict(strict=True, extra="forbid", frozen=True)`.

```python
from __future__ import annotations

import ast
from enum import StrEnum
from pathlib import PurePosixPath
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

STRICT_CFG = ConfigDict(strict=True, extra="forbid", frozen=True)


def _validate_rel_posix_path(path: str) -> str:
    if not path or "\x00" in path or "\\" in path:
        raise ValueError(f"Path must be a clean relative POSIX path: {path!r}")
    p = PurePosixPath(path)
    if p.is_absolute() or ".." in p.parts or any(ch in path for ch in "*?[]"):
        raise ValueError(f"Absolute paths, '..', and wildcards are forbidden: {path!r}")
    normalized = p.as_posix()
    if normalized in {".", ""}:
        raise ValueError(f"Path cannot be empty or '.': {path!r}")
    return normalized


class WriteOperation(StrEnum):
    EDIT = "edit"
    CREATE = "create"


class Fact(BaseModel):
    model_config = STRICT_CFG
    statement: Annotated[str, Field(min_length=1, max_length=1000)]
    source: Annotated[str, Field(min_length=1, max_length=500)]


class WritePermission(BaseModel):
    model_config = STRICT_CFG
    path: Annotated[str, Field(min_length=1)]
    operation: WriteOperation

    @field_validator("path")
    @classmethod
    def check_path(cls, v: str) -> str:
        return _validate_rel_posix_path(v)


class NewTestModule(BaseModel):
    model_config = STRICT_CFG
    path: Annotated[str, Field(min_length=1)]
    content: Annotated[str, Field(min_length=1)]

    @field_validator("path")
    @classmethod
    def check_test_path(cls, v: str) -> str:
        norm = _validate_rel_posix_path(v)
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
    objective: Annotated[str, Field(min_length=1, max_length=2000)]
    instructions: Annotated[str, Field(min_length=1, max_length=8000)]
    references: tuple[str, ...] = ()
    writes: Annotated[tuple[WritePermission, ...], Field(min_length=1)]
    existing_tests: tuple[str, ...] = ()
    new_tests: tuple[NewTestModule, ...] = ()

    @field_validator("references")
    @classmethod
    def check_refs(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(_validate_rel_posix_path(p) for p in v)

    @model_validator(mode="after")
    def check_step_invariants(self) -> Self:
        if not self.existing_tests and not self.new_tests:
            raise ValueError(f"Step {self.id!r} must declare at least one existing_test or new_test")
        write_paths = [w.path for w in self.writes]
        if len(write_paths) != len(set(write_paths)):
            raise ValueError(f"Step {self.id!r} contains duplicate write paths")
        test_paths = [t.path for t in self.new_tests]
        if len(test_paths) != len(set(test_paths)):
            raise ValueError(f"Step {self.id!r} contains duplicate new_tests paths")
        return self


class Plan(BaseModel):
    model_config = STRICT_CFG
    schema_version: Literal[1]
    base_commit: Annotated[str, Field(pattern=r"^[0-9a-f]{40}$")]
    goal: Annotated[str, Field(min_length=1, max_length=4000)]
    context: tuple[Fact, ...] = ()
    steps: Annotated[tuple[Step, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def check_unique_step_ids(self) -> Self:
        ids = [s.id for s in self.steps]
        if len(ids) != len(set(ids)):
            raise ValueError("Plan step IDs must be unique")
        return self
```

### 5.2 Two-Stage Plan Validation Rules

1. **At Submission (`start_plan` / `update_plan`) — zero local inference runs if any check fails:**

   * Pydantic strict parse succeeds (`schema_version == 1`, valid 40-char SHA, unique step IDs, nonempty `writes`, nonempty `existing_tests` or `new_tests`).

   * `base_commit` exists in the repository (`git cat-file -e <sha>^{commit}`).

   * Developer's main checkout has no uncommitted changes (`git status --porcelain` empty); if dirty, reject with a clear explanation of the uncommitted paths (never stash or reset).

   * Every `write.path` is inside `config.allowed_source_roots` and **not** inside `config.protected_test_roots` or `config.protected_extra_paths`.

   * Every `new_tests[i].path` is inside `config.protected_test_roots`, does not collide with an existing tracked test file at `base_commit`, and does not collide with a `new_tests` path from another step.

   * Track planned file creations across steps: if step `N` declares `operation="create"` for `p`, step `N+1` may declare `operation="edit"` for `p`, and no two steps may `create` the same `p`.

2. **At Step Entry (against the latest accepted checkpoint commit):**

   * Every `operation="edit"` target exists at the checkpoint (either tracked or created in an earlier accepted step).

   * Every `operation="create"` target is absent at the checkpoint.

   * Stale optional `references` are silently omitted from the prompt (logged as warnings).

   * Materialize `new_tests` into the private worktree and run pre-edit verification inside Docker:

     * Every `existing_tests` nodeid must be collected.

     * For `new_tests`, syntax/fixture/import errors unrelated to a missing new symbol pause immediately (`PRE_EDIT_TEST_ERROR`) so the planner fixes the test before any local inference runs. An `ImportError`/`AttributeError` for a missing planned symbol is allowed pre-edit and passed to the local agent as expected evidence.

## 6. SQLite Persistence, Locking & Crash Recovery (`storage.py` — Dev A)

### 6.1 Connection & PRAGMA Rules (Python 3.12 Gotcha)

In Python 3.12, `sqlite3.connect(path, autocommit=False)` opens an implicit transaction immediately, causing `PRAGMA journal_mode=WAL` to fail with `OperationalError` and `PRAGMA foreign_keys=ON` to be silently ignored. Always open with `autocommit=True`, apply PRAGMAs, and wrap multi-statement writes in explicit `BEGIN IMMEDIATE` ... `COMMIT`/`ROLLBACK` context managers.

```python
conn = sqlite3.connect(db_path, autocommit=True, check_same_thread=False)
conn.row_factory = sqlite3.Row
conn.execute("PRAGMA journal_mode=WAL;")
conn.execute("PRAGMA synchronous=NORMAL;")
conn.execute("PRAGMA busy_timeout=5000;")
conn.execute("PRAGMA foreign_keys=ON;")
```

### 6.2 Per-Repository Cross-Process Lock

Store lock files at `~/.local/state/specrail/locks/<sha256(repo_real_path)>.lock` inside a `0o700` directory using `filelock.FileLock` (`filelock>=4.6.1`). Acquire non-blocking (`timeout=0`) on `start_plan` and `resume_plan`. In addition, enforce a partial unique index in SQLite so only one non-terminal run (`state IN ('preparing', 'running', 'paused')`) can exist per `repo_path`.

### 6.3 SQLite Schema (DDL)

```sql
CREATE TABLE IF NOT EXISTS runs (
    run_id              TEXT PRIMARY KEY,
    request_id          TEXT NOT NULL UNIQUE,       -- Idempotency key for start_plan
    repo_path           TEXT NOT NULL,
    branch_name         TEXT NOT NULL,
    worktree_path       TEXT NOT NULL,
    base_commit         TEXT NOT NULL,
    current_commit      TEXT NOT NULL,
    state               TEXT NOT NULL CHECK (state IN ('preparing','running','paused','stopped','succeeded')),
    current_revision    INTEGER NOT NULL DEFAULT 1,
    active_step_index   INTEGER NOT NULL DEFAULT 0,
    pause_reason        TEXT,                       -- NULL unless state='paused'
    pause_summary       TEXT,
    baseline_tests_json TEXT,                       -- Full baseline nodeid -> outcome map
    pending_commit_json TEXT,                       -- Crash-reconciliation record: {parent_sha, expected_tree, step_id}
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_runs_one_active_per_repo
    ON runs (repo_path)
    WHERE state IN ('preparing', 'running', 'paused');

CREATE TABLE IF NOT EXISTS plan_revisions (
    run_id          TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    revision        INTEGER NOT NULL,
    plan_json       TEXT NOT NULL,
    reason          TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    PRIMARY KEY (run_id, revision)
);

CREATE TABLE IF NOT EXISTS step_states (
    run_id                  TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    step_id                 TEXT NOT NULL,
    assignment_hash         TEXT NOT NULL,          -- SHA-256 of canonical active step definition
    status                  TEXT NOT NULL CHECK (status IN ('pending','active','completed')),
    failed_attempts         INTEGER NOT NULL DEFAULT 0,
    active_elapsed_s        REAL NOT NULL DEFAULT 0.0,
    accepted_commit         TEXT,
    accepted_tests_json     TEXT,                   -- Mandatory nodeids locked in once step passes
    pre_edit_evidence_json  TEXT,
    PRIMARY KEY (run_id, step_id)
);

CREATE TABLE IF NOT EXISTS attempts (
    attempt_id          INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id              TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    step_id             TEXT NOT NULL,
    revision            INTEGER NOT NULL,
    candidate_hash      TEXT NOT NULL,              -- SHA-256 of sorted (rel_path, sha256(bytes))
    attempt_number      INTEGER NOT NULL,           -- 1..3 (0 if cached duplicate)
    outcome             TEXT NOT NULL CHECK (outcome IN ('passed','failed','infra_error','flaky')),
    failure_stage       TEXT,                       -- 'scope','syntax','focused','regression','timeout'
    summary_json        TEXT NOT NULL,
    diff_file_path      TEXT NOT NULL,              -- Private bounded diff file on disk
    log_file_path       TEXT NOT NULL,              -- Private bounded pytest log file on disk
    created_at          TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS usage_events (
    event_id            INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id              TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    step_id             TEXT,
    model_id            TEXT NOT NULL,
    prompt_tokens       INTEGER NOT NULL DEFAULT 0,
    completion_tokens   INTEGER NOT NULL DEFAULT 0,
    tool_calls          INTEGER NOT NULL DEFAULT 0,
    duration_ms         INTEGER NOT NULL DEFAULT 0,
    created_at          TEXT NOT NULL
);
```

### 6.4 Crash-Safe Commit Reconciliation (`git write-tree`)

Before executing `git commit`:

1. Stage only the verified allowed source files and the step's `new_tests` files.

2. Compute `expected_tree = git -C <wt> write-tree` and persist `pending_commit_json = {"parent_sha": current_commit, "expected_tree": expected_tree, "step_id": step.id}` in SQLite.

3. Run `git -C <wt> commit --no-verify -m "specrail(<step.id>): <short objective>"`.

4. Atomically update SQLite: set `current_commit = new_sha`, mark `step_states.status = 'completed'`, increment `active_step_index`, and clear `pending_commit_json = NULL`.

5. **On startup or `resume_plan`:** If `pending_commit_json` is non-null, inspect `HEAD^{tree}` and `HEAD^` in the worktree. If `HEAD^{tree} == expected_tree` and `HEAD^ == parent_sha`, finish step 4 without re-committing. If mismatched or unexpected worktree edits exist, transition to `PAUSED` (`RECONCILIATION_MISMATCH`) and never discard unexplained changes.

## 7. Coordinator State Machine & Lifecycle (`coordinator.py` — Dev A)

### 7.1 States & Legal Transitions

```python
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
```

### 7.2 Pause Reasons (`PauseReason`)

* `DIRTY_CHECKOUT` — Developer checkout had uncommitted changes at submission.

* `BASELINE_FAILED` — Base commit's full pytest suite failed, errored, or collected 0 tests.

* `STEP_ENTRY_ERROR` — An edit target is missing or a create target already exists at the accepted checkpoint. Correct the permission before resuming.

* `PRE_EDIT_TEST_ERROR` — A selected test was missing or test setup failed unexpectedly before implementation.

* `MAX_ATTEMPTS_REACHED` — Three distinct failing candidates evaluated for the active step.

* `AGENT_BLOCKED` — Local agent called `blocked(reason, missing_paths, evidence)`.

* `TIME_BUDGET_EXCEEDED` — 15-minute active-time budget reached (excludes paused time).

* `INFRA_UNAVAILABLE` — Inference endpoint unreachable/5xx/timeout or Docker daemon unavailable.

* `FLAKY_TEST_DETECTED` — Control snapshot vs candidate produced conflicting results on identical inputs.

* `RECONCILIATION_MISMATCH` — Crash recovery found unexplained worktree state.

### 7.3 Attempt Counting & Plan Revision Semantics

* **Candidate identity:** `candidate_hash = sha256` of sorted `(rel_path, sha256(file_bytes))` across all changed files under `step.writes`.

* **Free actions:** `search`, `read`, `edit`, `diff`, and tool-argument validation errors do **not** increment `failed_attempts`.

* **Duplicate submission:** If `candidate_hash` matches an earlier attempt for the same `(step_id, assignment_hash)`, return the cached verification summary without charging another attempt.

* **No-op submission:** If zero allowed source files changed relative to `current_commit`, reject without charging an attempt and remind the agent.

* **Revising a paused run (`update_plan`):**

  * Requires `expected_revision == run.current_revision` (rejects stale revisions).

  * Completed steps are immutable; `update_plan` replaces only unfinished steps (`steps[active_step_index:]`).

  * Compute `new_assignment_hash` from the canonical JSON of the active step's `(objective, instructions, writes, existing_tests, new_tests)` — **excluding `id` and `references`**.

  * **Only if `new_assignment_hash != old_assignment_hash`** does the coordinator archive the failed diff, reset the worktree to `current_commit`, reset `failed_attempts = 0` and `active_elapsed_s = 0.0`, and start a fresh local conversation.

  * Revising only later steps (or changing only step IDs/labels) leaves `failed_attempts` intact so a planner cannot unlock a 4th attempt by renaming a step.

## 8. MCP Server (`mcp_server.py`) & Claude Code `/spec` Skill (Dev A)

### 8.1 MCP Server Implementation (`mcp==2.3.0`)

* Use `from mcp.server import MCPServer` and `@asynccontextmanager async def app_lifespan(server: MCPServer)`.

* Inside `lifespan`, launch a single `anyio.create_task_group()` owning the background `CoordinatorWorker` so control calls (`get_status`, `inspect_run`, `stop_plan`) return immediately while a run executes.

* Raise `ToolError("...")` for user/planner-recoverable errors (invalid plan, stale revision, repo locked, dirty checkout) so Claude receives the exact corrective message.

* Return typed Pydantic `BaseModel` objects with `@mcp.tool(structured_output=True)` so both `content` and `structured_content` are guaranteed valid JSON.

* **Shutdown hygiene:** Claude Code sends `SIGINT` → `SIGTERM` (100 ms) → `SIGKILL` (400 ms) on exit. Inside `lifespan`'s `finally:` block, cancel the active inference stream and trigger `docker rm -f <active_container>` immediately with a tight 300 ms shield.

### 8.2 Exact 6 MCP Tool Signatures

| Tool | Required Inputs | Behavior & Structured Output |
| ----- | ----- | ----- |
| `start_plan` | `request_id: str`, `plan: Plan` | Idempotent on `request_id`. Validates plan & repo lock, creates run record, enqueues background worker, returns `StartPlanResult(run_id, state, branch_name, revision)` immediately |
| `get_status` | `run_id: str` | Non-blocking SQLite read. Returns `RunStatusResult(run_id, state, branch_name, revision, active_step_id, active_step_index, total_steps, failed_attempts, active_elapsed_s, current_commit, pause_reason, pause_summary, available_actions)`. The optional redacted summary includes reported missing paths and evidence. It clears on resume or stop. |
| `inspect_run` | `run_id: str`, `page: int = 1`, `page_size: int = 120` | Returns `InspectRunResult` with objective, checkpoint commit, changed paths, paginated candidate diff (`total_pages`), pre-edit evidence, per-attempt key errors, relevant project stack frames, and structured test results (secrets and ANSI noise stripped) |
| `stop_plan` | `run_id: str`, `reason: str = "user_requested"` | Cancels active inference HTTP stream, kills active Docker container (`docker rm -f`), waits for any in-flight Git commit to record, marks run `STOPPED`, preserves verified commits on branch |
| `update_plan` | `run_id: str`, `expected_revision: int`, `remaining_steps: list[Step]`, `reason: str` | Only valid when `state == PAUSED`. Validates remaining steps, increments `current_revision`, applies active-assignment hash check for attempt reset, returns `UpdatePlanResult` |
| `resume_plan` | `run_id: str`, `expected_revision: int`, `extend_budget_s: int = 0` | Only valid when `state == PAUSED`. Reconciles worktree/checkpoint, optionally extends time budget, transitions `PAUSED -> PREPARING`, re-enqueues worker |

### 8.3 `.mcp.json` (Repository Root)

```json
{
  "mcpServers": {
    "specrail": {
      "type": "stdio",
      "command": "uv",
      "args": ["run", "--directory", "${CLAUDE_PROJECT_DIR:-.}", "specrail-mcp"],
      "env": {
        "SPECRAIL_CONFIG": "${SPECRAIL_CONFIG}",
        "SPECRAIL_LOG_JSON": "1"
      }
    }
  }
}
```

### 8.4 Claude Code `/spec` Skill (`.claude/skills/spec/SKILL.md`)

```markdown
---
name: spec
description: Inspect the repository, clarify behavior with the developer, and submit a strict typed implementation plan to the SpecRail local coding harness.
argument-hint: "[feature, bug fix, or refactor request]"
disable-model-invocation: true
allowed-tools:
  - Read
  - Grep
  - Glob
  - Bash(git rev-parse:*)
  - Bash(git status:*)
  - Bash(git log:*)
  - mcp__specrail__start_plan
  - mcp__specrail__get_status
  - mcp__specrail__inspect_run
  - mcp__specrail__stop_plan
  - mcp__specrail__update_plan
  - mcp__specrail__resume_plan
---
You are the SpecRail cloud planner. Follow `Local_Coding_Agent.md` Section 2 strictly:

1. **Read before asking.** Check `git rev-parse HEAD` and `git status --porcelain`. If the checkout has uncommitted changes, stop and inform the developer before submitting a plan. Inspect relevant entry points, callers, fixtures, and existing tests.
2. **Clarify only behavioral choices.** Ask the developer only about ambiguities that change user-visible behavior or edge cases. Never ask about helper names or internal structure.
3. **Design acceptance tests.** Reuse existing pytest node IDs in `existing_tests` and author fresh test modules in `new_tests` under the project's test root for new behavior.
4. **Validate against the schema.** Read `${CLAUDE_SKILL_DIR}/plan_schema.json` before constructing the JSON plan. Keep related changes that must land together in one step.
5. **Confirm and submit.** Show the developer a brief summary (behavior, affected files, tests), then call `start_plan` with a fresh UUID `request_id`.
6. **Monitor & recover on demand.** Use `get_status`, `inspect_run`, `update_plan`, `resume_plan`, or `stop_plan` when asked. Never remove a failing acceptance test just to pass a step.

User request: $ARGUMENTS
```

## 9. Local Agent Loop, Tools & Inference Client (`inference.py`, `tools.py`, `agent.py` — Dev B)

### 9.1 `inference.py` Client Contract

The harness communicates exclusively over standard OpenAI-compatible `/v1/chat/completions` using the connection details provided in `config.toml` (`[inference]`). It makes no assumptions about the underlying server binary or model family.

* Instantiate `AsyncOpenAI(base_url=cfg.inference.base_url, api_key=cfg.inference.api_key or "EMPTY", max_retries=0, timeout=httpx.Timeout(connect=5.0, read=cfg.inference.request_timeout_s, write=10.0, pool=5.0))`.

* Forward `model=cfg.inference.model_id`, `max_tokens=cfg.inference.max_output_tokens`, any configured sampling fields (`temperature`, `top_p`), and `extra_body=cfg.inference.extra_body` verbatim. Never hardcode model-specific decoding settings in Python.

* Stream every completion (`stream=True, stream_options={"include_usage": True}`) inside the worker task and call `await stream.close()` in `finally:` so `stop_plan` aborts generation and releases the HTTP socket immediately.

* Wrap only the initial connection/stream-open step in `tenacity.AsyncRetrying` for `(httpx.ConnectError, httpx.RemoteProtocolError)` (max 2 retries, 0.5–2 s backoff). Never retry `4xx`, timeouts, or `CancelledError`. Classify endpoint failures (`INFRA_UNAVAILABLE`) separately from candidate test failures.

* Use `tool_choice="auto"` and validate every returned tool call's JSON arguments strictly via Pydantic before dispatching. If the model returns a malformed tool argument, return a short structured tool-error message so it can self-correct without consuming a verification attempt.

* Handle prose-only replies deterministically in the harness: if the model responds in prose with unverified source edits, automatically trigger `verify`; if zero source edits exist, inject a short reminder of the pending objective.

### 9.2 Local Agent Toolset (`tools.py`)

Expose exactly these 6 OpenAI function tools to the local model. Validate every tool call's arguments via strict Pydantic models before execution; return validation errors as tool-result messages (free of the 3-attempt count).

| Tool | Parameters | Exact Behavior & Guardrails |
| ----- | ----- | ----- |
| `search` | `query: str`, `path: str = "."`, `is_regex: bool = False`, `max_results: int = 40` | Runs `rg --json` (or `pathspec` + `os.walk` fallback) over tracked files + current step's authorized new files. Excludes `.git/`, `.env*`, secrets, `__pycache__/`, caches, and future steps. Returns `[{path, line, excerpt}]` paginated |
| `read` | `path: str`, `start_line: int = 1`, `end_line: int = 200` | Resolves path inside worktree, blocks excluded/secret paths, returns numbered lines (`L42: ...`) plus `total_lines` and `truncated: bool` |
| `edit` | `path: str`, `operation: "edit" \| "create"`, `edits: list[{old_str, new_str}] \| None`, `content: str \| None` | Checks `path` is in active `step.writes` AND outside protected test/config paths before reading or touching bytes. For `"edit"`: validates every `old_str` has `content.count(old_str) == 1` and no overlapping spans in memory first, then writes atomically and returns unified diff summary. For `"create"`: creates missing parents inside allowed source root and writes full `content` atomically. Newly created files may be edited for the rest of the step |
| `diff` | `path: str \| None = None` | Returns `git diff` of candidate source changes relative to `current_commit` (bounded to 8 KB per call; supports per-file filtering) |
| `verify` | `summary: str` | Hands control to `verifier.py` 4-stage gate. Returns structured pass/fail result (stage, failing nodeids, focused tracebacks, expected vs observed) |
| `blocked` | `reason: str`, `missing_paths: list[str] = []`, `evidence: str = ""` | Immediately pauses the run (`PauseReason.AGENT_BLOCKED`) and attaches structured evidence for the cloud planner |

### 9.3 Context Window Compaction (`agent.py`)

* Start each step with a fresh message list: `[system_prompt, initial_step_brief]` containing: `goal`, `context` facts, active `step` (`objective`, `instructions`, `writes`, `references`), full bodies of `new_tests` and referenced `existing_tests` (or exact paths if > 4 KB), and a compact summary of accepted commits from earlier steps.

* Track exact `prompt_tokens` from `stream_options.include_usage` after each turn, adding a conservative char-ratio delta (`len(new_messages_json) // 3`) for newly appended tool results before the next request.

* **Compaction trigger:** When `estimated_prompt_tokens > (cfg.inference.context_window - cfg.inference.max_output_tokens - 2048)`:

  1. Pin: `system_prompt`, `initial_step_brief`, current `diff` summary, last `verify` failure report, and the most recent 2 complete `(assistant tool_calls -> tool results)` pairs.

  2. Drop oldest `read`/`search` tool results first (replacing dropped tool content with `"[omitted earlier read of <path>; re-read if needed]"` so **every `tool_call_id` retains a matching `tool` message** — never orphan a tool call or tool result).

  3. Never carry `reasoning_content` across turns or send raw reasoning to the cloud planner.

## 10. Git Worktree Workspace & Docker Verifier (`workspace.py`, `verifier.py` — Dev B)

### 10.1 Git Worktree Manager (`workspace.py`)

All `git` commands run via `asyncio.create_subprocess_exec("git", "-C", str(path), ...)` with `env={**os.environ, "GIT_TERMINAL_PROMPT": "0"}`. Read-only commands (`status`, `diff`, `rev-parse`) always include `--no-optional-locks`.

* **Branch naming:** `specrail/<run_id[:8]>-<slug>` created at `base_commit`:

  ```bash
  git -C <repo> worktree add -b <branch_name> <worktree_path> <base_commit>
  ```

* **Protected file hash snapshot:** Before starting a step's agent loop, compute SHA-256 hashes of every file under `protected_test_roots`, `protected_extra_paths`, and the materialized `new_tests` files. Recheck all hashes in Gate Stage 1 and Stage 4 before committing.

* **Cleanup:** On `SUCCEEDED`, remove the temporary worktree (`git worktree remove --force <wt>` + `git worktree prune`) while keeping the branch and final report. On `STOPPED` or `PAUSED`, preserve the worktree if dirty so `inspect_run` can read failed diffs.

### 10.2 Hardened Docker Execution (`verifier.py`)

1. **Disposable snapshot:** Copy tracked files (excluding `.git/`, host secrets, caches) plus authorized new source files and current step's `new_tests` into a fresh temporary directory `/tmp/specrail-snap-<uuid>`. Never mount the live worktree or `.git` into the container.

2. **Exact `docker run` invocation:**

   ```text
   docker run
     --rm --init
     --name specrail-verify-<uuid>
     --network=none
     --read-only
     --tmpfs /tmp:rw,noexec,nosuid,size=<tmpfs_size>
     -e TMPDIR=/tmp
     -e PYTHONDONTWRITEBYTECODE=1
     -e PYTHONPATH=/harness_plugin:<colon_joined_import_paths>
     --cpus=<cpus>
     --memory=<memory>
     --memory-swap=<memory>
     --pids-limit=<pids_limit>
     --cap-drop=ALL
     --security-opt=no-new-privileges:true
     --user <container_user>
     -w <workdir>
     -v <snapshot_dir>:<workdir>:ro
     -v <plugin_dir>:/harness_plugin:ro
     <docker_image>
     pytest -p _harness_reporter -o cache_dir=/tmp/.pytest_cache --tb=short <validated_nodeids...>
   ```

3. **Timeout & cancellation cleanup:** Wrap `await asyncio.wait_for(proc.communicate(), timeout=cfg.docker.test_timeout_s)` in `try ... except (TimeoutError, asyncio.CancelledError):` and always execute `await asyncio.shield(kill_container(container_name))` running `docker rm -f <container_name>` before handling timeout or re-raising `CancelledError`.

### 10.3 Zero-Dependency Pytest Reporter (`_harness_reporter.py`)

Mount `src/specrail/_harness_reporter.py` read-only at `/harness_plugin/_harness_reporter.py`. It requires **zero packages** beyond `pytest` inside the target image and emits a single sentinel-delimited JSON line to `stdout` at session finish:

```python
from __future__ import annotations

import json
import sys
from typing import Any

SENTINEL = "__SPECRAIL_PYTEST_REPORT__:"


class _SpecRailReporter:
    def __init__(self) -> None:
        self.collected: list[str] = []
        self.collect_errors: list[dict[str, Any]] = []
        self.outcomes: dict[str, dict[str, Any]] = {}

    def pytest_collection_finish(self, session: Any) -> None:
        self.collected = [item.nodeid for item in session.items]

    def pytest_collectreport(self, report: Any) -> None:
        if report.outcome == "failed":
            self.collect_errors.append({
                "nodeid": report.nodeid,
                "longrepr": report.longreprtext[-4000:],
            })

    def pytest_runtest_logreport(self, report: Any) -> None:
        entry = self.outcomes.setdefault(report.nodeid, {"phases": {}})
        entry["phases"][report.when] = {
            "outcome": report.outcome,
            "duration": round(float(report.duration), 4),
            "wasxfail": getattr(report, "wasxfail", None),
            "longrepr": report.longreprtext[-4000:] if report.failed else "",
        }

    def pytest_sessionfinish(self, session: Any, exitstatus: int) -> None:
        payload = {
            "exitstatus": int(exitstatus),
            "collected": self.collected,
            "collect_errors": self.collect_errors,
            "outcomes": self.outcomes,
        }
        sys.stdout.write(f"\n{SENTINEL}{json.dumps(payload)}\n")
        sys.stdout.flush()


def pytest_configure(config: Any) -> None:
    config.pluginmanager.register(_SpecRailReporter(), "_specrail_reporter")
```

### 10.4 Four-Stage Verification Gate

1. **Stage 1 — Scope, Integrity & Syntax:** Confirm `git status` changed files are a nonempty subset of `step.writes`, all protected test/config hashes match pre-edit hashes, and `ast.parse()` succeeds on every changed `.py` file.

2. **Stage 2 — Focused Checks:** Run Docker `pytest` on `step.existing_tests + [m.path for m in step.new_tests]`. Require `exitstatus == 0`, zero `collect_errors`, every declared `existing_test` collected and `passed` in all executed phases (`setup`/`call`/`teardown`, never `skipped` or `xfail`), and at least one runnable `passed` case collected from every `new_tests` module.

3. **Stage 3 — Full Regression Suite:** If Stage 2 did not already cover the full suite, run Docker `pytest` with no nodeid filter. Require `exitstatus == 0`, every previously passing baseline test still present and `passed`, and every previously accepted mandatory test from earlier steps still `passed`.

4. **Stage 4 — Control Check & Commit:**

   * **On timeout or runner crash (exit codes 2, 3, 4, or container OOM/timeout):** Re-run the exact command against the last accepted checkpoint snapshot in a fresh container. If the control passes and the candidate reproducibly fails, charge 1 failed attempt; if control also fails or results conflict on identical inputs, pause (`INFRA_UNAVAILABLE` or `FLAKY_TEST_DETECTED`) without charging an attempt.

   * **On pass:** Re-verify protected file hashes, stage only verified source files and `new_tests`, run crash-safe `git write-tree` + commit, and advance `active_step_index`.

## 11. CLI, Day 1 Fixture & Release Verification Plan

### 11.1 `cli.py` Commands (`typer>=0.29.3` — Dev B)

Use `Annotated[..., typer.Option(...)]` exclusively (do not use removed Click `click_type` hooks).

| Command | Purpose |
| ----- | ----- |
| `specrail export-schema` | Writes `Plan.model_json_schema()` to `.claude/skills/spec/plan_schema.json` |
| `specrail init-config <repo>` | Scaffolds a trusted external `config.toml` under `~/.config/specrail/projects/` |
| `specrail check-env <config>` | Verifies `git`, `docker`, `rg`, Docker image availability, **and** asserts `python -c "import <module>; print(<module>.__file__)"` inside the container resolves inside `/workspace/` (catching accidental preinstalled-wheel imports) |
| `specrail qualify <config>` | Runs the Day 1 qualification fixture against the configured inference endpoint (locate definition → read caller → 2-file edit → recover from deliberate assertion failure) and prints model ID, configured context, token usage, and elapsed time |
| `specrail eval <config> <suite>` | Runs the Section 10 benchmark suite (bug fix, cross-module feature, refactor) against hidden evaluation tests and outputs the comparison table |

### 11.2 Day 1 Shared Python Fixture (`fixtures/orders_api/` — Dev B)

Build this on Day 1 morning so both tracks integrate against the same realistic repo (matching `Local_Coding_Agent.md` Section 9):

* `src/orders_api/schemas.py` — Request/filter dataclasses or Pydantic models.

* `src/orders_api/repository.py` — In-memory/SQLite UTC-timestamped order query + pagination layer.

* `src/orders_api/service.py` — Orders listing service + separate CSV export service.

* `src/orders_api/time_utils.py` — Existing UTC date conversion helper (tests the agent's ability to discover and reuse an unlisted helper).

* `tests/test_orders.py` & `tests/test_export.py` — Existing passing pagination, unfiltered listing, and CSV header tests.

* `Dockerfile` — `python:3.12-slim` installing `pytest` and project dependencies (never installing `orders_api` as a wheel into site-packages; relies strictly on `PYTHONPATH=/workspace/src`).

### 11.3 Automated Release Checks (`tests/test_release_checks.py` — Paired)

Every release bullet in `Local_Coding_Agent.md` Section 10 maps 1-to-1 to an automated test in `tests/test_release_checks.py`:

| Release Check | Automated Test Case |
| ----- | ----- |
| Reject raw prompt / invalid plan / duplicate run / stale revision | `test_rejects_invalid_plan_and_stale_revision`, `test_single_active_run_lock` |
| Future-step isolation | `test_future_step_marker_absent_from_prompt_and_worktree` |
| Cross-file discovery & write boundary enforcement | `test_agent_discovers_unlisted_caller_and_blocks_test_or_escape_writes` |
| Free tool turns & duplicate candidate caching | `test_tool_retries_and_identical_candidate_do_not_consume_attempts` |
| Regression gate & missing/skipped mandatory test blocking | `test_focused_pass_with_regression_or_skipped_mandatory_blocks_commit` |
| 3-failure pause & revision anti-gaming | `test_third_failure_pauses_and_later_step_revision_keeps_attempt_count` |
| Infra failure preservation & crash/stop reconciliation | `test_endpoint_down_preserves_work`, `test_stop_and_restart_no_duplicate_commits` |
| Clean developer checkout & branch hygiene | `test_success_branch_contents_and_untouched_developer_checkout` |

## 12. Five-Day 2-Developer Execution Checklist

| Day | Dev A · Control Plane (`dev-a/control`) | Dev B · Execution Plane (`dev-b/execution`) | Daily EOD Integration Gate (on `main`) |
| ----- | ----- | ----- | ----- |
| **Day 1** | **Hr 1 (Paired):** Freeze `pyproject.toml`, `schemas.py`, `config.py`, `protocols.py` on `main`. Then build `logging_config.py`, `storage.py` (SQLite DDL + `filelock`), `coordinator.py` state machine, and `test_schemas.py` + `test_storage_coordinator.py` on Protocol fakes | Build `fixtures/orders_api/` + `Dockerfile`, `inference.py`, `tools.py`, `agent.py` loop, `_harness_reporter.py`, `verifier.py`, and `cli.py` (`check-env`, `qualify`) | Both branches merge cleanly; `specrail qualify` passes 2-file edit + Docker `pytest` on `orders_api`; Dev A's state machine & SQLite tests pass on fakes |
| **Day 2** | Build `.mcp.json`, `.claude/skills/spec/SKILL.md`, `plan_schema.json`, `mcp_server.py` (`start_plan`, `get_status`, `lifespan` worker), and submission validators | Build `workspace.py` (git worktree, protected file hashes, `diff`), context compaction in `agent.py`, and `test_agent_tools.py` + `test_workspace_verifier.py` | Wire real `Workspace`, `Verifier`, and `Agent` into `coordinator.py`; `/spec` in Claude Code produces 1 verified Git commit via MCP |
| **Day 3** | Add sequential step advancement, candidate-hash attempt tracking, duplicate caching, 15-minute active budget, and step-entry validation in `coordinator.py` | Add prose-completion auto-verify, `blocked` tool, full 4-stage focused + regression gate in `verifier.py`, and crash-safe `git write-tree` commits in `workspace.py` | 2-step `orders_api` date-filter + CSV export run hits a real failing assertion, repairs locally, and finishes with an untouched checkout |
| **Day 4** | Add `inspect_run`, `stop_plan`, `update_plan` (active-assignment hash check), `resume_plan`, and startup crash reconciliation | Add timeout control-snapshot & flakiness detection in `verifier.py`, clean `stop_plan` stream/container abort, and `specrail eval`. **Paired:** write `tests/test_release_checks.py` | Forced 3rd failure pauses; revised active step resumes from checkpoint; terminal `stop_plan` halts inference & container cleanly; all release checks green |
| **Day 5** | Feature freeze. Rehearse clean install (`uv sync --frozen`, `.mcp.json`, `/spec` workflow) and verify final branch hygiene & error messages | Run the 3-task evaluation suite (bug fix, cross-module feature, refactor) against hidden tests and compile the token/cost/time report | Live multi-file change, real test-failure recovery trace, and measured report ready for demo |
