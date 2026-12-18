"""Authorize reads and writes inside a single step's worktree."""

from __future__ import annotations

import fnmatch
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from specrail.config import ProjectConfig
from specrail.paths import relative_path, under
from specrail.protocols import StepControlProtocol
from specrail.schemas import (
    Step,
    WriteOperation,
)
from specrail.workspace import (
    Workspace,
    resolve_inside,
)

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


class FileAccess:
    def __init__(self, context: ToolContext) -> None:
        self.ctx = context
        self.root = context.worktree.resolve()
        self._permissions = {w.path: w.operation for w in context.step.writes}

    def diff_path(self, path: str) -> str:
        rel = self.clean(path)
        if rel not in self._permissions:
            raise ToolArgumentError(f"{rel} is not a source file of this step")
        return rel

    def clean(self, rel: str) -> str:
        rel = rel.strip()
        if rel.startswith("./"):
            rel = rel[2:]
        stripped = rel.rstrip("/")
        if rel.startswith("/") or ".." in stripped.split("/"):
            raise ToolArgumentError(
                f"{rel!r} is outside the repository worktree; search, read, diff and edit only "
                "accept relative paths inside the repo (external/site-packages files are inaccessible)"
            )
        try:
            return relative_path(stripped)
        except ValueError as exc:
            raise ToolArgumentError(str(exc)) from None

    def readable(self, rel: str) -> Path:
        if rel in {".", "./", ""}:
            return self.root
        rel = self.clean(rel)
        if is_excluded(rel):
            raise ToolArgumentError(f"{rel} is excluded (secrets, caches or VCS internals)")
        return resolve_inside(self.root, rel)

    async def writable(self, rel: str, operation: str) -> Path:
        """Authorize a write on the resolved target. Raises before any byte changes."""
        rel = self.clean(rel)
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
