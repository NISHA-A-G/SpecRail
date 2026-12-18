"""Build disposable snapshots and run the fixed pytest command in isolated containers."""

from __future__ import annotations

import asyncio
import contextlib
import io
import os
import shutil
import tarfile
import tempfile
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, runtime_checkable

from specrail._harness_reporter import SENTINEL
from specrail.config import DockerConfig
from specrail.permissions import is_excluded
from specrail.schemas import (
    CollectionError,
    VerificationReport,
)
from specrail.workspace import Workspace, resolve_inside

_REPORTER = Path(__file__).with_name("_harness_reporter.py")
_TAIL = 16000
# Exit codes that mean the runner, not the candidate's assertions, went wrong.
_CRASH_CODES = frozenset({2, 3, 137, 139})
_DOCKER_FAILURE_CODES = frozenset({125, 126, 127})


class InfrastructureError(RuntimeError):
    """Docker or the image is unavailable. Pause with INFRA_UNAVAILABLE; charge nothing."""


@dataclass(frozen=True, slots=True)
class RunnerResult:
    report: VerificationReport | None
    returncode: int
    timed_out: bool
    output_tail: str

    @property
    def crashed(self) -> bool:
        return self.timed_out or self.report is None or self.returncode in _CRASH_CODES

    def as_report(self) -> VerificationReport:
        """A report even when the runner died, so callers always see a failure."""
        if self.report is not None and not self.crashed:
            return self.report
        reason = "timed out" if self.timed_out else f"exited {self.returncode} without a report"
        return VerificationReport(
            exitstatus=self.returncode or 3,
            collected=self.report.collected if self.report else (),
            collect_errors=(
                CollectionError(nodeid="<runner>", longrepr=f"pytest {reason}\n{self.output_tail}"),
            ),
            outcomes=dict(self.report.outcomes) if self.report else {},
        )


def parse_report(stdout: str) -> VerificationReport | None:
    for line in reversed(stdout.splitlines()):
        if line.startswith(SENTINEL):
            try:
                return VerificationReport.model_validate_json(line[len(SENTINEL) :])
            except ValueError:
                return None
    return None


def _tail(text: str) -> str:
    lines = [line for line in text.splitlines() if not line.startswith(SENTINEL)]
    return "\n".join(lines)[-_TAIL:]


@dataclass(frozen=True, slots=True)
class CheckResult:
    argv: tuple[str, ...]
    returncode: int
    timed_out: bool
    output: str


@runtime_checkable
class CheckRunner(Protocol):
    async def run_check(self, snapshot: Path, argv: Sequence[str]) -> CheckResult: ...


class PytestRunner(Protocol):
    async def run(self, snapshot: Path, nodeids: Sequence[str]) -> RunnerResult: ...
    async def kill(self) -> None: ...


def pytest_args(nodeids: Sequence[str]) -> list[str]:
    for node in nodeids:
        if not node or node.startswith(("-", "@")) or "\0" in node:
            raise ValueError(f"Refusing unsafe pytest selector: {node!r}")
    return [
        "-p",
        "_harness_reporter",
        "-p",
        "no:cacheprovider",
        "--continue-on-collection-errors",
        "--tb=short",
        "-q",
        *nodeids,
    ]


class DockerRunner:
    """Runs pytest in a fresh, locked-down, non-root container per invocation."""

    def __init__(self, docker: DockerConfig) -> None:
        self.cfg = docker
        self._active: set[str] = set()
        self._plugin_dir: Path | None = None

    def plugin_dir(self) -> Path:
        if self._plugin_dir is None or not self._plugin_dir.exists():
            directory = Path(tempfile.mkdtemp(prefix="specrail-plugin-"))
            shutil.copyfile(_REPORTER, directory / "_harness_reporter.py")
            _make_world_readable(directory)
            self._plugin_dir = directory
        return self._plugin_dir

    def command(self, snapshot: Path, name: str, argv: Sequence[str]) -> list[str]:
        cfg = self.cfg
        import_paths = ":".join(f"{cfg.workdir}/{p}" for p in cfg.python_import_paths)
        return [
            "docker",
            "run",
            "--rm",
            "--init",
            "--name",
            name,
            "--network=none",
            "--read-only",
            "--tmpfs",
            f"/tmp:rw,noexec,nosuid,size={cfg.tmpfs_size}",
            "-e",
            "TMPDIR=/tmp",
            "-e",
            "HOME=/tmp",
            "-e",
            "XDG_CACHE_HOME=/tmp/.cache",
            "-e",
            "PYTHONPYCACHEPREFIX=/tmp/.pycache",
            "-e",
            "RUFF_CACHE_DIR=/tmp/.ruff_cache",
            "-e",
            "MYPY_CACHE_DIR=/tmp/.mypy_cache",
            "-e",
            "PYTHONDONTWRITEBYTECODE=1",
            "-e",
            f"PYTHONPATH=/harness_plugin:{import_paths}",
            f"--cpus={cfg.cpus}",
            f"--memory={cfg.memory}",
            f"--memory-swap={cfg.memory}",
            f"--pids-limit={cfg.pids_limit}",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges:true",
            "--user",
            cfg.container_user,
            "-w",
            cfg.workdir,
            "-v",
            f"{snapshot}:{cfg.workdir}:ro",
            "-v",
            f"{self.plugin_dir()}:/harness_plugin:ro",
            cfg.image,
            *argv,
        ]

    async def _execute(self, snapshot: Path, argv: Sequence[str]) -> tuple[int, str, str, bool]:
        name = f"specrail-verify-{uuid.uuid4().hex[:12]}"
        try:
            proc = await asyncio.create_subprocess_exec(
                *self.command(snapshot, name, argv),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except FileNotFoundError as exc:
            raise InfrastructureError("docker executable not found") from exc
        self._active.add(name)
        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(), timeout=self.cfg.test_timeout_s
            )
        except (TimeoutError, asyncio.CancelledError) as exc:
            await asyncio.shield(self._remove(name))
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
            await asyncio.shield(proc.wait())
            if isinstance(exc, asyncio.CancelledError):
                raise
            return 124, "", "", True
        finally:
            self._active.discard(name)
        out, err = stdout.decode(errors="replace"), stderr.decode(errors="replace")
        code = proc.returncode if proc.returncode is not None else -1
        if code in _DOCKER_FAILURE_CODES and SENTINEL not in out:
            raise InfrastructureError(f"docker run failed ({code}): {err.strip()[-1500:]}")
        return code, out, err, False

    async def run(self, snapshot: Path, nodeids: Sequence[str]) -> RunnerResult:
        code, out, err, timed_out = await self._execute(
            snapshot, ["python", "-m", "pytest", *pytest_args(nodeids)]
        )
        return RunnerResult(
            report=None if timed_out else parse_report(out),
            returncode=code,
            timed_out=timed_out,
            output_tail=_tail(out + ("\n" + err if err else "")),
        )

    async def run_check(self, snapshot: Path, argv: Sequence[str]) -> CheckResult:
        cmd = tuple(argv)
        if not cmd or any(not arg or "\0" in arg for arg in cmd):
            raise ValueError("Refusing empty or NUL check command")
        code, out, err, timed_out = await self._execute(snapshot, cmd)
        combined = out if not err else (f"{out}\n{err}" if out else err)
        return CheckResult(
            argv=cmd,
            returncode=code,
            timed_out=timed_out,
            output=combined[-_TAIL:].strip(),
        )

    async def check_import(self, snapshot: Path, module: str) -> str:
        """Return the file the image imports ``module`` from, with the snapshot mounted."""
        script = "import importlib,sys; print(importlib.import_module(sys.argv[1]).__file__)"
        code, out, err, timed_out = await self._execute(snapshot, ["python", "-c", script, module])
        if timed_out or code != 0:
            raise InfrastructureError(f"import check failed ({code}): {(err or out)[-1500:]}")
        return out.strip().splitlines()[-1] if out.strip() else ""

    async def _remove(self, name: str) -> None:
        proc = await asyncio.create_subprocess_exec(
            "docker",
            "rm",
            "-f",
            name,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await proc.wait()

    async def kill(self) -> None:
        for name in list(self._active):
            await asyncio.shield(self._remove(name))


def _make_world_readable(root: Path) -> None:
    """The container runs as an unprivileged user; snapshots are mounted read-only."""
    if os.name != "posix":
        return
    for directory, _, files in os.walk(root):
        os.chmod(directory, 0o755)
        for name in files:
            os.chmod(Path(directory) / name, 0o644)


async def snapshot_worktree(workspace: Workspace, worktree: Path) -> Path:
    """Copy visible project files (tracked plus authorized new files) to a fresh directory."""
    files = [rel for rel in await workspace.list_files(worktree) if not is_excluded(rel)]
    return await asyncio.to_thread(_copy_snapshot, worktree, files)


def _copy_snapshot(worktree: Path, files: list[str]) -> Path:
    dest = Path(tempfile.mkdtemp(prefix="specrail-snap-"))
    try:
        for rel in files:
            source = resolve_inside(worktree, rel)
            target = dest / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
        _make_world_readable(dest)
    except BaseException:
        shutil.rmtree(dest, ignore_errors=True)
        raise
    return dest


async def snapshot_commit(worktree: Path, commit: str, extra: dict[str, bytes]) -> Path:
    """Checkpoint contents from ``git archive`` plus the active step's test modules."""
    proc = await asyncio.create_subprocess_exec(
        "git",
        "-C",
        str(worktree),
        "archive",
        "--format=tar",
        commit,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    data, err = await proc.communicate()
    if proc.returncode != 0:
        raise InfrastructureError(f"git archive failed: {err.decode(errors='replace')[-500:]}")
    dest = Path(tempfile.mkdtemp(prefix="specrail-control-"))
    try:
        with tarfile.open(fileobj=io.BytesIO(data)) as archive:
            members = [
                m
                for m in archive.getmembers()
                if (m.isfile() or m.isdir()) and not is_excluded(m.name)
            ]
            archive.extractall(dest, members=members, filter="data")
        for rel, content in extra.items():
            target = resolve_inside(dest, rel)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        _make_world_readable(dest)
    except BaseException:
        shutil.rmtree(dest, ignore_errors=True)
        raise
    return dest
