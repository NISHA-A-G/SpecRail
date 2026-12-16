"""The local agent's six tools, their path guards and a validating dispatcher.

Every call is validated with a Pydantic model before anything touches the filesystem.
Invalid arguments come back as short tool errors so the model can correct itself; they
never consume a verification attempt. Write authorization is decided on the resolved path,
every time, independently of what the plan or the model claims.
"""

from __future__ import annotations

import asyncio
import difflib
import fnmatch
import itertools
import json
import re
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from specrail.config import ProjectConfig
from specrail.events import EventKind, emit_event
from specrail.paths import relative_path, under
from specrail.protocols import StepControlProtocol
from specrail.schemas import (
    GateResult,
    PauseReason,
    Step,
    StepExecutionOutcome,
    VerificationReport,
    WriteOperation,
)
from specrail.workspace import (
    Workspace,
    WorkspaceError,
    atomic_write_bytes,
    resolve_inside,
)

MAX_READ_LINES = 400
MAX_READ_CHARS = 48_000
MAX_DIFF_CHARS = 8_000
MAX_EXCERPT = 200
MAX_FILE_BYTES = 2_000_000

_EXCLUDED_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".tox",
        ".nox",
        ".specrail",
        ".ssh",
        ".gnupg",
        ".aws",
    }
)
_SECRET_PATTERNS = (
    ".env",
    ".env.*",
    "*.env",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "*.crt",
    "id_rsa*",
    "id_ed25519*",
    "id_ecdsa*",
    ".netrc",
    ".pypirc",
    ".npmrc",
    "credentials*",
    "*secret*",
    "*.sqlite",
    "*.sqlite3",
    "*.db",
)


def is_excluded(rel: str) -> bool:
    """Paths never shown to the model: VCS internals, caches, secrets and harness state."""
    parts = PurePosixPath(rel).parts
    if any(part in _EXCLUDED_DIRS or part.endswith(".egg-info") for part in parts):
        return True
    name = parts[-1].lower() if parts else ""
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in _SECRET_PATTERNS)


def is_binary(data: bytes) -> bool:
    return b"\0" in data[:8192]


class ToolArgumentError(ValueError):
    """Invalid or unauthorized tool request. Free of the attempt count."""


# ---------------------------------------------------------------- argument models

_ARGS = ConfigDict(extra="forbid", frozen=True)
RelPath = Annotated[str, Field(min_length=1, max_length=512)]


class SearchArgs(BaseModel):
    model_config = _ARGS
    query: Annotated[str, Field(min_length=1, max_length=500)]
    path: RelPath = "."
    is_regex: bool = False
    max_results: Annotated[int, Field(ge=1, le=200)] = 40
    offset: Annotated[int, Field(ge=0)] = 0


class ReadArgs(BaseModel):
    model_config = _ARGS
    path: RelPath
    start_line: Annotated[int, Field(ge=1)] = 1
    end_line: Annotated[int, Field(ge=1)] = 200


class Replacement(BaseModel):
    model_config = _ARGS
    old_str: Annotated[str, Field(min_length=1)]
    new_str: str


class EditArgs(BaseModel):
    model_config = _ARGS
    path: RelPath
    operation: Literal["edit", "create"] = "edit"
    edits: list[Replacement] | None = None
    content: str | None = None


class DiffArgs(BaseModel):
    model_config = _ARGS
    path: RelPath | None = None


class VerifyArgs(BaseModel):
    model_config = _ARGS
    summary: Annotated[str, Field(max_length=4000)] = ""


class BlockedArgs(BaseModel):
    model_config = _ARGS
    reason: Annotated[str, Field(min_length=1, max_length=4000)]
    missing_paths: list[RelPath] = Field(default_factory=list)
    evidence: Annotated[str, Field(max_length=8000)] = ""


_ARG_MODELS: dict[str, type[BaseModel]] = {
    "search": SearchArgs,
    "read": ReadArgs,
    "edit": EditArgs,
    "diff": DiffArgs,
    "verify": VerifyArgs,
    "blocked": BlockedArgs,
}


def _fn(
    name: str, description: str, properties: dict[str, Any], required: list[str]
) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": required,
                "additionalProperties": False,
            },
        },
    }


# Hand-written, flat JSON Schemas: no $ref or anyOf, which some local tool parsers mishandle.
TOOL_SPECS: list[dict[str, Any]] = [
    _fn(
        "search",
        "Find files whose path contains the query and lines containing it, across project "
        "source, tests, docs and configuration. Returns path:line: excerpt. Literal match "
        "unless is_regex is true.",
        {
            "query": {"type": "string", "description": "Text (or regex) to find"},
            "path": {"type": "string", "description": "Directory or file to search, default '.'"},
            "is_regex": {"type": "boolean"},
            "max_results": {"type": "integer", "minimum": 1, "maximum": 200},
            "offset": {"type": "integer", "minimum": 0, "description": "Skip this many results"},
        },
        ["query"],
    ),
    _fn(
        "read",
        "Read a file with line numbers, or list a directory. Use start_line/end_line for "
        "large files.",
        {
            "path": {"type": "string"},
            "start_line": {"type": "integer", "minimum": 1},
            "end_line": {"type": "integer", "minimum": 1},
        },
        ["path"],
    ),
    _fn(
        "edit",
        "Change one authorized source file. operation='edit' applies exact replacements: each "
        "old_str must match exactly once (include surrounding lines to make it unique). "
        "operation='create' writes the full content of a new authorized file. All "
        "replacements are checked before any byte changes.",
        {
            "path": {"type": "string"},
            "operation": {"type": "string", "enum": ["edit", "create"]},
            "edits": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"old_str": {"type": "string"}, "new_str": {"type": "string"}},
                    "required": ["old_str", "new_str"],
                    "additionalProperties": False,
                },
            },
            "content": {"type": "string", "description": "Full file content for create"},
        },
        ["path", "operation"],
    ),
    _fn(
        "diff",
        "Show your current changes relative to the last accepted checkpoint.",
        {"path": {"type": "string", "description": "Optional single file"}},
        [],
    ),
    _fn(
        "verify",
        "Submit the current changes for the step's mandatory tests and the full regression "
        "suite. Each distinct failing candidate uses one of a limited number of attempts.",
        {"summary": {"type": "string", "description": "What you changed and why"}},
        ["summary"],
    ),
    _fn(
        "blocked",
        "Stop and explain to the planner why the step cannot be completed: a missing write "
        "permission, an inconsistent requirement or an unavailable dependency.",
        {
            "reason": {"type": "string"},
            "missing_paths": {"type": "array", "items": {"type": "string"}},
            "evidence": {"type": "string"},
        },
        ["reason"],
    ),
]
TOOL_NAMES = frozenset(_ARG_MODELS)


# ---------------------------------------------------------------- results


@dataclass(slots=True)
class ToolResult:
    content: str
    gate: GateResult | None = None
    outcome: StepExecutionOutcome | None = None
    edited: bool = False
    error: bool = False
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def terminal(self) -> bool:
        """The step ends: passed, paused by the control, or blocked."""
        if self.outcome is not None:
            return True
        return self.gate is not None and (
            self.gate.outcome == "passed" or self.gate.pause_reason is not None
        )


def _clip(text: str, limit: int) -> str:
    return (
        text
        if len(text) <= limit
        else text[: limit // 2] + "\n…[truncated]…\n" + text[-limit // 2 :]
    )


_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def report_failures(
    report: VerificationReport | None, mandatory: frozenset[str], limit: int = 6000
) -> str:
    """Compact failure evidence: collection errors, then failing or missing cases."""
    if report is None:
        return ""
    lines: list[str] = []
    for error in report.collect_errors:
        lines.append(f"COLLECTION ERROR {error.nodeid}:\n{_ANSI.sub('', error.longrepr)[-1500:]}")
    for node in sorted(mandatory - set(report.collected)):
        lines.append(f"NOT COLLECTED {node}")
    for node, case in report.outcomes.items():
        if case.passed:
            continue
        for when, phase in case.phases.items():
            if phase.outcome == "passed" and phase.wasxfail is None:
                continue
            detail = _ANSI.sub("", phase.longrepr)[-1500:]
            label = "XFAIL/XPASS" if phase.wasxfail is not None else phase.outcome.upper()
            lines.append(f"{label} {node} [{when}]\n{detail}".rstrip())
    return _clip("\n\n".join(lines), limit)


def describe_gate(result: GateResult) -> str:
    head = f"VERIFY {result.outcome.upper()} (stage: {result.stage})\n{result.summary}"
    if result.outcome == "passed":
        return head
    evidence = report_failures(result.regression, result.mandatory_ids) or report_failures(
        result.focused, result.mandatory_ids
    )
    return f"{head}\n\n{evidence}".rstrip()


# ---------------------------------------------------------------- dispatcher


@dataclass
class ToolContext:
    config: ProjectConfig
    workspace: Workspace
    worktree: Path
    step: Step
    checkpoint: str
    control: StepControlProtocol
    created: set[str] = field(default_factory=set)

    @property
    def write_paths(self) -> tuple[str, ...]:
        return tuple(w.path for w in self.step.writes)


class ToolDispatcher:
    def __init__(self, context: ToolContext) -> None:
        self.ctx = context
        self.root = context.worktree.resolve()
        self._permissions = {w.path: w.operation for w in context.step.writes}
        self._rg = shutil.which("rg")

    async def dispatch(
        self,
        name: str,
        arguments: str,
        *,
        turn: int | None = None,
        call_id: str | None = None,
    ) -> ToolResult:
        t0 = time.monotonic()
        model = _ARG_MODELS.get(name)
        if model is None:
            result = ToolResult(
                f"ERROR: unknown tool {name!r}. Use one of {sorted(TOOL_NAMES)}.", error=True
            )
            emit_event(
                EventKind.TOOL_STARTED,
                turn=turn,
                call_id=call_id,
                tool=name,
                summary="<unknown tool>",
            )
            self._emit_finished(
                name, result, turn=turn, call_id=call_id, elapsed_s=time.monotonic() - t0
            )
            return result
        try:
            raw = json.loads(arguments or "{}")
            if not isinstance(raw, dict):
                raise ValueError("arguments must be a JSON object")
            args = model.model_validate(raw)
        except (ValueError, ValidationError) as exc:
            result = ToolResult(
                f"ERROR: invalid arguments for {name}: {_short_error(exc)}", error=True
            )
            emit_event(
                EventKind.TOOL_STARTED,
                turn=turn,
                call_id=call_id,
                tool=name,
                summary="<invalid arguments>",
            )
            self._emit_finished(
                name, result, turn=turn, call_id=call_id, elapsed_s=time.monotonic() - t0
            )
            return result
        emit_event(
            EventKind.TOOL_STARTED,
            turn=turn,
            call_id=call_id,
            tool=name,
            summary=_summarize_args(name, args),
        )
        try:
            handler = getattr(self, f"_{name}")
            result = await handler(args)
        except (ToolArgumentError, WorkspaceError) as exc:
            result = ToolResult(f"ERROR: {exc}", error=True)
        except (OSError, UnicodeDecodeError) as exc:
            result = ToolResult(f"ERROR: {type(exc).__name__}: {exc}", error=True)
        modified_files: list[str] | None = None
        if result.edited:
            _, modified_files = await self.ctx.workspace.compute_candidate_hash(
                self.ctx.worktree, self.ctx.write_paths
            )
        self._emit_finished(
            name,
            result,
            turn=turn,
            call_id=call_id,
            elapsed_s=time.monotonic() - t0,
            modified_files=modified_files,
        )
        return result

    def _emit_finished(
        self,
        name: str,
        result: ToolResult,
        *,
        turn: int | None,
        call_id: str | None,
        elapsed_s: float,
        modified_files: list[str] | None = None,
    ) -> None:
        payload: dict[str, Any] = {
            "turn": turn,
            "call_id": call_id,
            "tool": name,
            "duration_ms": int(elapsed_s * 1000),
            "ok": not result.error,
            "edited": result.edited,
            **result.meta,
        }
        if modified_files is not None:
            payload["modified_files"] = modified_files
        if result.error:
            payload["error"] = result.content[:300]
        emit_event(EventKind.TOOL_FINISHED, **payload)

    # ------------------------------------------------------------ path guards

    def _clean(self, rel: str) -> str:
        rel = rel.strip()
        if rel.startswith("./"):
            rel = rel[2:]
        try:
            return relative_path(rel.rstrip("/"))
        except ValueError as exc:
            raise ToolArgumentError(str(exc)) from None

    def readable(self, rel: str) -> Path:
        if rel in {".", "./", ""}:
            return self.root
        rel = self._clean(rel)
        if is_excluded(rel):
            raise ToolArgumentError(f"{rel} is excluded (secrets, caches or VCS internals)")
        return resolve_inside(self.root, rel)

    async def writable(self, rel: str, operation: str) -> Path:
        """Authorize a write on the resolved target. Raises before any byte changes."""
        rel = self._clean(rel)
        ctx = self.ctx
        permitted = self._permissions.get(rel)
        if permitted is None:
            raise ToolArgumentError(
                f"{rel} is not in this step's write permissions {sorted(self._permissions)}. "
                "Use blocked if the step needs it."
            )
        if (
            ctx.workspace.is_protected(rel)
            or under(rel, tuple(t.path for t in ctx.step.new_tests))
            or not under(rel, ctx.config.allowed_source_roots)
            or rel in ctx.config.allowed_source_roots
            or is_excluded(rel)
        ):
            raise ToolArgumentError(f"{rel} is protected and cannot be written by the agent")
        target = resolve_inside(self.root, rel)
        roots = [resolve_inside(self.root, r) for r in ctx.config.allowed_source_roots]
        if not any(target.is_relative_to(r) for r in roots):
            raise ToolArgumentError(f"{rel} resolves outside the allowed source roots")
        exists = target.exists()
        if exists and (target.is_symlink() or not target.is_file()):
            raise ToolArgumentError(f"{rel} is not a regular file")
        if operation == "edit":
            if not exists:
                hint = " Use operation='create'." if permitted == WriteOperation.CREATE else ""
                raise ToolArgumentError(f"{rel} does not exist.{hint}")
        else:
            if permitted != WriteOperation.CREATE:
                raise ToolArgumentError(f"{rel} may only be edited, not created")
            if (
                exists
                and rel not in ctx.created
                and await ctx.workspace.is_tracked_at_head(ctx.worktree, rel)
            ):
                raise ToolArgumentError(f"{rel} already exists at the checkpoint; edit it instead")
        return target

    # ------------------------------------------------------------ tools

    async def _search(self, args: SearchArgs) -> ToolResult:
        base = self.readable(args.path)
        base_rel = "" if base == self.root else base.relative_to(self.root).as_posix()
        try:
            pattern = re.compile(args.query if args.is_regex else re.escape(args.query))
        except re.error as exc:
            raise ToolArgumentError(f"invalid regex: {exc}") from None
        files = [
            rel
            for rel in await self.ctx.workspace.list_files(
                self.ctx.worktree, *([base_rel] if base_rel else [])
            )
            if not is_excluded(rel)
        ]
        needle = args.query.lower()
        hits: list[str] = [
            f"{rel} (path match)" for rel in files if not args.is_regex and needle in rel.lower()
        ]
        hits.extend(await self._content_hits(files, args, pattern, base_rel))
        page = hits[args.offset : args.offset + args.max_results]
        if not page:
            return ToolResult(
                f"No matches for {args.query!r} under {args.path}.",
                meta={"query": args.query, "path": args.path, "shown": 0, "total_hits": 0},
            )
        more = len(hits) - args.offset - len(page)
        footer = (
            f"\n… {more} more results; repeat with offset={args.offset + len(page)}"
            if more > 0
            else ""
        )
        return ToolResult(
            "\n".join(page) + footer,
            meta={
                "query": args.query,
                "path": args.path,
                "shown": len(page),
                "total_hits": len(hits),
            },
        )

    async def _content_hits(
        self, files: list[str], args: SearchArgs, pattern: re.Pattern[str], base_rel: str
    ) -> list[str]:
        limit = args.offset + args.max_results + 1
        if self._rg and files:
            hits = await self._rg_hits(set(files), args, limit, base_rel)
            if hits is not None:
                return hits
        hits = []
        for rel in files:
            path = self.root / rel
            try:
                data = path.read_bytes()
            except OSError:
                continue
            if len(data) > MAX_FILE_BYTES or is_binary(data):
                continue
            for number, line in enumerate(data.decode("utf-8", errors="replace").splitlines(), 1):
                if pattern.search(line):
                    hits.append(f"{rel}:{number}: {line.strip()[:MAX_EXCERPT]}")
                    if len(hits) >= limit:
                        return hits
        return hits

    async def _rg_hits(
        self, files: set[str], args: SearchArgs, limit: int, base_rel: str
    ) -> list[str] | None:
        """ripgrep over the base directory, keeping only files the guards allow."""
        assert self._rg is not None
        cmd = [self._rg, "--json", "--no-config", "--hidden", "--sort", "path"]
        cmd += ["--max-filesize", "2M"]
        if not args.is_regex:
            cmd.append("--fixed-strings")
        cmd += ["--regexp", args.query, "--", base_rel or "."]
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=self.root,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await proc.communicate()
        if proc.returncode not in (0, 1):
            return None
        hits: list[str] = []
        for raw in stdout.decode("utf-8", errors="replace").splitlines():
            event = json.loads(raw)
            if event.get("type") != "match":
                continue
            data = event["data"]
            rel = data["path"].get("text", "").replace("\\", "/").removeprefix("./")
            if rel not in files:
                continue
            text = data["lines"].get("text", "")
            hits.append(f"{rel}:{data['line_number']}: {text.strip()[:MAX_EXCERPT]}")
            if len(hits) >= limit:
                break
        return hits

    async def _read(self, args: ReadArgs) -> ToolResult:
        target = self.readable(args.path)
        if target.is_dir():
            rel = "" if target == self.root else target.relative_to(self.root).as_posix()
            files = [
                f
                for f in await self.ctx.workspace.list_files(
                    self.ctx.worktree, *([rel] if rel else [])
                )
                if not is_excluded(f)
            ]
            return ToolResult(
                f"Directory {args.path} ({len(files)} files):\n" + "\n".join(files[:300]),
                meta={"path": args.path, "is_dir": True, "file_count": len(files)},
            )
        rel = target.relative_to(self.root).as_posix()
        if not target.is_file():
            raise ToolArgumentError(f"{rel} does not exist")
        if not await self.ctx.workspace.list_files(self.ctx.worktree, rel):
            raise ToolArgumentError(f"{rel} is ignored or not part of the project")
        data = target.read_bytes()
        if is_binary(data):
            raise ToolArgumentError(f"{rel} is a binary file")
        lines = data.decode("utf-8", errors="replace").splitlines()
        start = min(args.start_line, max(len(lines), 1))
        end = min(max(args.end_line, start), start + MAX_READ_LINES - 1, len(lines))
        body: list[str] = []
        size = 0
        for number in range(start, end + 1):
            line = f"L{number}: {lines[number - 1]}"
            size += len(line) + 1
            if size > MAX_READ_CHARS:
                end = number - 1
                break
            body.append(line)
        truncated = end < len(lines)
        header = f"{rel} lines {start}-{end} of {len(lines)}" + (
            f" (truncated; continue with start_line={end + 1})" if truncated else ""
        )
        return ToolResult(
            header + "\n" + "\n".join(body),
            meta={
                "path": rel,
                "is_dir": False,
                "start_line": start,
                "end_line": end,
                "total_lines": len(lines),
            },
        )

    async def _edit(self, args: EditArgs) -> ToolResult:
        target = await self.writable(args.path, args.operation)
        rel = target.relative_to(self.root).as_posix()
        if args.operation == "create":
            if args.content is None or args.edits:
                raise ToolArgumentError("create requires content and no edits")
            new_text = args.content
            old_text = target.read_text(encoding="utf-8") if target.exists() else ""
            target.parent.mkdir(parents=True, exist_ok=True)
            await self.writable(rel, "create")  # recheck after creating parents
            atomic_write_bytes(target, new_text.encode())
            self.ctx.created.add(rel)
        else:
            if not args.edits or args.content is not None:
                raise ToolArgumentError("edit requires a non-empty edits list and no content")
            old_text = target.read_bytes().decode("utf-8")
            new_text = _apply_replacements(rel, old_text, args.edits)
            if new_text == old_text:
                raise ToolArgumentError("the replacements leave the file unchanged")
            atomic_write_bytes(target, new_text.encode())
        diff = "".join(
            difflib.unified_diff(
                old_text.splitlines(keepends=True),
                new_text.splitlines(keepends=True),
                f"a/{rel}",
                f"b/{rel}",
                n=1,
            )
        )
        added = sum(
            1 for line in diff.splitlines() if line.startswith("+") and not line.startswith("+++")
        )
        removed = sum(
            1 for line in diff.splitlines() if line.startswith("-") and not line.startswith("---")
        )
        return ToolResult(
            f"Updated {rel}.\n{_clip(diff, 3000)}",
            edited=True,
            meta={
                "path": rel,
                "operation": args.operation,
                "added_lines": added,
                "removed_lines": removed,
                "diff": _clip(diff, 3500),
            },
        )

    async def _diff(self, args: DiffArgs) -> ToolResult:
        if args.path is not None:
            rel = self._clean(args.path)
            if rel not in self._permissions:
                raise ToolArgumentError(f"{rel} is not a source file of this step")
            paths: tuple[str, ...] = (rel,)
        else:
            paths = self.ctx.write_paths
        text = await self.ctx.workspace.get_diff(
            self.ctx.worktree, self.ctx.checkpoint, paths=paths
        )
        if not text.strip():
            return ToolResult(
                "No changes relative to the checkpoint.",
                meta={"path": args.path, "has_changes": False},
            )
        if len(text) > MAX_DIFF_CHARS:
            text = text[:MAX_DIFF_CHARS] + "\n…[diff truncated; pass path to see one file]"
        return ToolResult(text, meta={"path": args.path, "has_changes": True})

    async def _verify(self, args: VerifyArgs) -> ToolResult:
        result = await self.ctx.control.verify(args.summary)
        meta = {"outcome": result.outcome, "stage": result.stage}
        if result.outcome == "no_change":
            return ToolResult(
                "VERIFY REJECTED: no source changes relative to the checkpoint. "
                "Implement the objective before verifying. No attempt was used.",
                gate=result,
                meta=meta,
            )
        return ToolResult(describe_gate(result), gate=result, meta=meta)

    async def _blocked(self, args: BlockedArgs) -> ToolResult:
        missing = tuple(self._clean(p) for p in args.missing_paths)
        outcome = StepExecutionOutcome(
            summary=args.reason,
            pause_reason=PauseReason.AGENT_BLOCKED,
            missing_paths=missing,
            evidence=args.evidence,
        )
        return ToolResult(
            "Reported to the planner. Stop here.",
            outcome=outcome,
            meta={"reason": args.reason[:300], "missing_paths": list(missing)},
        )


def _apply_replacements(rel: str, text: str, edits: list[Replacement]) -> str:
    """Validate every span against the original text, then apply them together.

    Models write ``\\n``; a CRLF file gets its own line endings in both match and replacement.
    """
    crlf = "\r\n" in text
    spans: list[tuple[int, int, str]] = []
    for number, item in enumerate(edits, 1):
        old_str, new_str = item.old_str, item.new_str
        if crlf and "\r" not in old_str:
            old_str = old_str.replace("\n", "\r\n")
            new_str = new_str.replace("\r\n", "\n").replace("\n", "\r\n")
        count = text.count(old_str)
        if count == 0:
            raise ToolArgumentError(
                f"edit {number}: old_str not found in {rel}. Re-read the file; it may have changed "
                "or whitespace may differ."
            )
        if count > 1:
            raise ToolArgumentError(
                f"edit {number}: old_str matches {count} places in {rel}; include more context"
            )
        start = text.index(old_str)
        spans.append((start, start + len(old_str), new_str))
    spans.sort()
    for (_, end, _), (start, _, _) in itertools.pairwise(spans):
        if start < end:
            raise ToolArgumentError("edits overlap; combine them into one replacement")
    pieces: list[str] = []
    cursor = 0
    for start, end, replacement in spans:
        pieces.append(text[cursor:start])
        pieces.append(replacement)
        cursor = end
    pieces.append(text[cursor:])
    return "".join(pieces)


def _summarize_args(name: str, args: BaseModel) -> str:
    if isinstance(args, SearchArgs):
        where = f" in {args.path}" if args.path != "." else ""
        return f'"{args.query[:80]}"{where}'
    if isinstance(args, ReadArgs):
        return f"{args.path}:{args.start_line}-{args.end_line}"
    if isinstance(args, EditArgs):
        detail = f", {len(args.edits)} edits" if args.edits else ""
        return f"{args.path} ({args.operation}{detail})"
    if isinstance(args, DiffArgs):
        return args.path or "all allowed files"
    if isinstance(args, VerifyArgs):
        return args.summary[:160] or "(no summary)"
    if isinstance(args, BlockedArgs):
        return args.reason[:160]
    return name


def _short_error(exc: Exception) -> str:
    if isinstance(exc, ValidationError):
        return "; ".join(
            f"{'.'.join(str(p) for p in err['loc']) or 'arguments'}: {err['msg']}"
            for err in exc.errors()[:5]
        )
    return str(exc)[:300]
