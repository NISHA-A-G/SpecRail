"""Private Git worktree management through the git CLI (WorkspaceProtocol).

Every path received here is rechecked against the resolved worktree: lexical plan checks
alone never authorize filesystem access. Nothing in this module stashes, resets or cleans
the developer's own checkout.
"""

from __future__ import annotations

import asyncio
import difflib
import hashlib
import os
import tempfile
from collections.abc import Iterable, Mapping
from pathlib import Path, PurePosixPath

from specrail.config import ProjectConfig
from specrail.paths import relative_path, under
from specrail.schemas import Step

# Files that configure test collection, wherever they live, belong to the harness.
PROTECTED_NAMES = frozenset({"conftest.py", "pytest.ini", "pyproject.toml", "setup.cfg", "tox.ini"})
GIT_ENV = {"GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0", "LC_ALL": "C"}
_FALLBACK_IDENTITY = ("-c", "user.name=SpecRail", "-c", "user.email=specrail@localhost")


class GitError(RuntimeError):
    def __init__(self, args: Iterable[str], returncode: int, stderr: str) -> None:
        self.returncode = returncode
        self.stderr = stderr
        super().__init__(f"git {' '.join(args)} failed ({returncode}): {stderr.strip()[:800]}")


class WorkspaceError(RuntimeError):
    """A workspace invariant was violated. Never resolved by discarding changes."""


async def run_git(
    cwd: Path,
    *args: str,
    check: bool = True,
    env: Mapping[str, str] | None = None,
) -> str:
    proc = await asyncio.create_subprocess_exec(
        "git",
        "-C",
        str(cwd),
        *args,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env={**os.environ, **GIT_ENV, **(env or {})},
    )
    stdout, stderr = await proc.communicate()
    if check and proc.returncode != 0:
        raise GitError(args, proc.returncode or 0, stderr.decode(errors="replace"))
    return stdout.decode("utf-8", errors="surrogateescape")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1 << 16), b""):
            digest.update(block)
    return digest.hexdigest()


def atomic_write_bytes(target: Path, data: bytes) -> None:
    """Same-directory temp file, fsync, then os.replace. The temp file never survives."""
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as stream:
        tmp = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            stream.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        if target.exists():
            os.chmod(tmp, target.stat().st_mode & 0o777)
        else:
            os.chmod(tmp, 0o644)
        os.replace(tmp, target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def resolve_inside(root: Path, rel: str) -> Path:
    """Resolve ``rel`` under ``root``, refusing traversal and symlinks at any level."""
    try:
        relative_path(rel)
    except ValueError as exc:
        raise WorkspaceError(str(exc)) from None
    root = root.resolve()
    candidate = root.joinpath(*PurePosixPath(rel).parts)
    current = root
    for part in PurePosixPath(rel).parts:
        current = current / part
        if current.is_symlink():
            raise WorkspaceError(f"Symbolic links are not permitted: {rel}")
    resolved = candidate.resolve()
    if not resolved.is_relative_to(root):
        raise WorkspaceError(f"Path escapes the workspace: {rel}")
    return resolved


def parse_status_z(output: str) -> list[str]:
    """Paths from ``git status --porcelain=v1 -z``. Renames report both sides."""
    paths: list[str] = []
    entries = output.split("\0")
    index = 0
    while index < len(entries):
        entry = entries[index]
        index += 1
        if len(entry) < 4:
            continue
        code, path = entry[:2], entry[3:]
        paths.append(path)
        if "R" in code or "C" in code:
            if index < len(entries) and entries[index]:
                paths.append(entries[index])
            index += 1
    return paths


def existing_regular_files(root: Path, rels: Iterable[str]) -> list[str]:
    base = root.resolve()
    return [
        rel for rel in sorted(set(rels)) if (base / rel).is_file() and not (base / rel).is_symlink()
    ]


def hash_files(root: Path, rels: Iterable[str]) -> dict[str, str]:
    base = root.resolve()
    return {rel: sha256_file(base / rel) for rel in rels}


def _prepare_destination(dest: Path) -> None:
    if dest.exists() and any(dest.iterdir()):
        raise WorkspaceError(f"Worktree destination is not empty: {dest}")
    dest.parent.mkdir(parents=True, exist_ok=True)


def _resolved(path: Path) -> Path:
    return path.resolve()


def _exists(path: Path) -> bool:
    return path.exists()


def _new_file_diffs(root: Path, rels: list[str]) -> list[str]:
    base = root.resolve()
    parts = []
    for rel in rels:
        file = base / rel
        if not file.is_file() or file.is_symlink():
            continue
        lines = file.read_bytes().decode("utf-8", errors="replace").splitlines(keepends=True)
        parts.append(
            f"diff --git a/{rel} b/{rel}\nnew file\n"
            + "".join(difflib.unified_diff([], lines, "/dev/null", f"b/{rel}"))
        )
    return parts


class Workspace:
    """WorkspaceProtocol over a private worktree of ``config.repo_path``."""

    def __init__(self, config: ProjectConfig) -> None:
        self.config = config
        self._identity: tuple[str, ...] | None = None

    # ----------------------------------------------------------------- inspection

    def is_protected(self, rel: str) -> bool:
        return (
            under(rel, self.config.protected_test_roots + self.config.protected_extra_paths)
            or PurePosixPath(rel).name in PROTECTED_NAMES
        )

    async def verify_clean_checkout(self, repo_path: Path) -> list[str]:
        out = await run_git(repo_path, "status", "--porcelain=v1", "-z", "--untracked-files=all")
        return sorted(set(parse_status_z(out)))

    async def changed_paths(self, worktree: Path) -> list[str]:
        """Every path that differs from HEAD, including untracked files not ignored."""
        out = await run_git(worktree, "status", "--porcelain=v1", "-z", "--untracked-files=all")
        return sorted(set(parse_status_z(out)))

    async def is_tracked_at_head(self, worktree: Path, rel: str) -> bool:
        out = await run_git(worktree, "ls-tree", "--name-only", "HEAD", "--", rel)
        return out.strip() == rel

    async def head(self, worktree: Path) -> str:
        return (await run_git(worktree, "rev-parse", "--verify", "HEAD^{commit}")).strip()

    async def list_files(self, worktree: Path, *pathspecs: str) -> list[str]:
        """Tracked plus untracked, non-ignored files that currently exist."""
        out = await run_git(
            worktree,
            "ls-files",
            "-z",
            "--cached",
            "--others",
            "--exclude-standard",
            "--",
            *pathspecs,
        )
        return existing_regular_files(worktree, filter(None, out.split("\0")))

    # ----------------------------------------------------------------- lifecycle

    async def create_worktree(
        self, repo_path: Path, base_commit: str, branch: str, dest: Path
    ) -> Path:
        await run_git(repo_path, "check-ref-format", "--branch", branch)
        await run_git(repo_path, "cat-file", "-e", f"{base_commit}^{{commit}}")
        _prepare_destination(dest)
        await run_git(repo_path, "worktree", "add", "-b", branch, str(dest), base_commit)
        return _resolved(dest)

    async def remove_worktree(self, repo_path: Path, worktree: Path) -> None:
        if _exists(worktree):
            await run_git(repo_path, "worktree", "remove", "--force", str(worktree))
        await run_git(repo_path, "worktree", "prune")

    async def materialize_new_tests(self, worktree: Path, step: Step) -> dict[str, str]:
        hashes: dict[str, str] = {}
        for module in step.new_tests:
            if not under(module.path, self.config.protected_test_roots):
                raise WorkspaceError(f"New test outside protected test roots: {module.path}")
            target = resolve_inside(worktree, module.path)
            data = module.content.encode()
            if target.exists():
                if not target.is_file():
                    raise WorkspaceError(f"New test path is not a file: {module.path}")
                if await self.is_tracked_at_head(worktree, module.path):
                    raise WorkspaceError(f"New test would overwrite a tracked file: {module.path}")
            target.parent.mkdir(parents=True, exist_ok=True)
            resolve_inside(worktree, module.path)  # recheck after creating parents
            atomic_write_bytes(target, data)
            hashes[module.path] = sha256_bytes(data)
        return hashes

    async def snapshot_protected_hashes(self, worktree: Path) -> dict[str, str]:
        protected = [rel for rel in await self.list_files(worktree) if self.is_protected(rel)]
        return hash_files(worktree, protected)

    # ----------------------------------------------------------------- candidates

    async def compute_candidate_hash(
        self, worktree: Path, allowed_paths: tuple[str, ...]
    ) -> tuple[str, list[str]]:
        """Digest of sorted ``(path, sha256)`` over allowed paths that differ from HEAD."""
        if not allowed_paths:
            return sha256_bytes(b""), []
        out = await run_git(
            worktree,
            "status",
            "--porcelain=v1",
            "-z",
            "--untracked-files=all",
            "--",
            *allowed_paths,
        )
        allowed = set(allowed_paths)
        changed = sorted(p for p in set(parse_status_z(out)) if p in allowed)
        digest = hashlib.sha256()
        for rel in changed:
            target = resolve_inside(worktree, rel)
            content_hash = sha256_file(target) if target.is_file() else "<deleted>"
            digest.update(f"{rel}\0{content_hash}\n".encode())
        return digest.hexdigest(), changed

    async def get_diff(
        self,
        worktree: Path,
        base_commit: str,
        path: str | None = None,
        *,
        paths: tuple[str, ...] | None = None,
    ) -> str:
        """Unified diff against ``base_commit``, including untracked files."""
        selected: tuple[str, ...] = (path,) if path else (paths or ())
        for rel in selected:
            relative_path(rel)
        tracked = await run_git(
            worktree,
            "diff",
            "--no-color",
            "--no-ext-diff",
            "--no-renames",
            base_commit,
            "--",
            *selected,
        )
        out = await run_git(
            worktree, "ls-files", "-z", "--others", "--exclude-standard", "--", *selected
        )
        parts = [tracked] if tracked else []
        parts.extend(_new_file_diffs(worktree, sorted(filter(None, out.split("\0")))))
        return "".join(p if p.endswith("\n") else p + "\n" for p in parts)

    async def reset_to_commit(self, worktree: Path, commit_sha: str) -> None:
        """Restore the private worktree to a checkpoint. The caller archives the diff first."""
        await run_git(worktree, "reset", "--hard", "--quiet", commit_sha)
        await run_git(worktree, "clean", "-fd", "--quiet")

    # ----------------------------------------------------------------- commits

    async def stage_and_write_tree(self, worktree: Path, paths: list[str]) -> str:
        if not paths:
            raise WorkspaceError("Nothing to stage")
        for rel in paths:
            resolve_inside(worktree, rel)
        await run_git(worktree, "reset", "--quiet")  # index back to HEAD, worktree untouched
        await run_git(worktree, "add", "--all", "--", *paths)
        staged = set(
            filter(
                None,
                (await run_git(worktree, "diff", "--cached", "--name-only", "-z")).split("\0"),
            )
        )
        if not staged:
            raise WorkspaceError("Staging produced no change")
        if not staged <= set(paths):
            raise WorkspaceError(f"Unexpected staged paths: {sorted(staged - set(paths))}")
        return (await run_git(worktree, "write-tree")).strip()

    async def staged_file_hashes(self, worktree: Path, paths: list[str]) -> dict[str, str]:
        """SHA-256 of each staged blob, to compare with the bytes that were tested."""
        result: dict[str, str] = {}
        for rel in paths:
            proc = await asyncio.create_subprocess_exec(
                "git",
                "-C",
                str(worktree),
                "cat-file",
                "blob",
                f":{rel}",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env={**os.environ, **GIT_ENV},
            )
            data, _ = await proc.communicate()
            if proc.returncode == 0:
                result[rel] = sha256_bytes(data)
        return result

    async def _commit_identity(self, worktree: Path) -> tuple[str, ...]:
        if self._identity is None:
            name = (await run_git(worktree, "config", "user.name", check=False)).strip()
            email = (await run_git(worktree, "config", "user.email", check=False)).strip()
            self._identity = () if name and email else _FALLBACK_IDENTITY
        return self._identity

    async def commit_staged(self, worktree: Path, message: str) -> str:
        identity = await self._commit_identity(worktree)
        await run_git(worktree, *identity, "commit", "--no-verify", "--quiet", "-m", message)
        return await self.head(worktree)

    async def inspect_head_tree_and_parent(self, worktree: Path) -> tuple[str, str, str]:
        head = await self.head(worktree)
        tree = (await run_git(worktree, "rev-parse", "--verify", "HEAD^{tree}")).strip()
        parent = (
            await run_git(worktree, "rev-parse", "--verify", "--quiet", "HEAD^", check=False)
        ).strip()
        return head, tree, parent
