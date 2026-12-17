"""Read-only run discovery and plan lookup for the CLI."""

from __future__ import annotations

import contextlib
import json
import sqlite3
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class RunRecord:
    run_id: str
    repo_path: Path
    branch_name: str
    state: str
    active_step_index: int
    total_steps: int
    steps: tuple[str, ...]
    base_commit: str
    current_commit: str
    pause_reason: str | None
    created_at: str
    updated_at: str


def detect_git_root(cwd: Path | None = None) -> Path | None:
    try:
        done = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if done.returncode != 0 or not done.stdout.strip():
        return None
    return Path(done.stdout.strip()).resolve()


def _connect_readonly(db_path: Path) -> sqlite3.Connection | None:
    if not db_path.exists():
        return None
    conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=2.0)
    conn.row_factory = sqlite3.Row
    return conn


# Read state and its matching revision in one SQLite snapshot, including during replans.
_RUNS = """
SELECT r.*, p.plan_json
FROM runs AS r
LEFT JOIN plan_revisions AS p
ON p.run_id = r.run_id AND p.revision = r.current_revision
"""


def _row_to_record(row: sqlite3.Row) -> RunRecord:
    steps: tuple[str, ...] = ()
    if row["plan_json"] is not None:
        with contextlib.suppress(ValueError, TypeError, KeyError, AttributeError):
            steps = tuple(str(step["id"]) for step in json.loads(row["plan_json"])["steps"])
    return RunRecord(
        run_id=str(row["run_id"]),
        repo_path=Path(str(row["repo_path"])),
        branch_name=str(row["branch_name"]),
        state=str(row["state"]),
        active_step_index=int(row["active_step_index"]),
        total_steps=len(steps),
        steps=steps,
        base_commit=str(row["base_commit"]),
        current_commit=str(row["current_commit"]),
        pause_reason=str(row["pause_reason"]) if row["pause_reason"] else None,
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


def list_runs(
    state_dir: Path, *, repo_path: Path | None = None, limit: int = 20
) -> list[RunRecord]:
    conn = _connect_readonly(state_dir / "specrail.sqlite3")
    if conn is None:
        return []
    try:
        sql = _RUNS
        args: list[Any] = []
        if repo_path is not None:
            sql += " WHERE repo_path = ?"
            args.append(str(repo_path.resolve()))
        sql += " ORDER BY updated_at DESC, created_at DESC LIMIT ?"
        args.append(limit)
        rows = conn.execute(sql, args).fetchall()
        return [_row_to_record(row) for row in rows]
    finally:
        conn.close()


def resolve_run(
    state_dir: Path,
    run_id_or_prefix: str | None = None,
    *,
    repo_path: Path | None = None,
    preferred_repo: Path | None = None,
    last: bool = False,
) -> RunRecord | None:
    db_path = state_dir / "specrail.sqlite3"
    conn = _connect_readonly(db_path)
    if conn is None:
        if run_id_or_prefix:
            raise LookupError(f"No SpecRail runs found in {state_dir}")
        return None
    try:
        if run_id_or_prefix:
            rows = conn.execute(
                _RUNS + " WHERE substr(r.run_id, 1, length(?)) = ? ORDER BY r.created_at DESC",
                (run_id_or_prefix, run_id_or_prefix),
            ).fetchall()
            if not rows:
                raise LookupError(f"No run matching {run_id_or_prefix!r}")
            exact = [r for r in rows if r["run_id"] == run_id_or_prefix]
            if len(exact) == 1:
                return _row_to_record(exact[0])
            if len(rows) > 1:
                choices = ", ".join(str(r["run_id"])[:12] for r in rows[:5])
                raise LookupError(f"Ambiguous run prefix {run_id_or_prefix!r}: {choices}")
            return _row_to_record(rows[0])

        # Explicit configuration restricts the search. The current Git root only
        # affects ordering, allowing fallback to a different project.
        filters = []
        args: list[str] = []
        if not last:
            filters.append("r.state IN ('preparing', 'running', 'paused')")
        if repo_path is not None:
            filters.append("r.repo_path = ?")
            args.append(str(repo_path.resolve()))
        sql = _RUNS
        if filters:
            sql += " WHERE " + " AND ".join(filters)
        sql += " ORDER BY "
        if repo_path is None and preferred_repo is not None:
            sql += "(r.repo_path = ?) DESC, "
            args.append(str(preferred_repo.resolve()))
        sql += "r.updated_at DESC, r.created_at DESC LIMIT 1"
        row = conn.execute(sql, args).fetchone()
        return _row_to_record(row) if row is not None else None
    finally:
        conn.close()
