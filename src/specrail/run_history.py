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


def _row_to_record(conn: sqlite3.Connection, row: sqlite3.Row) -> RunRecord:
    plan_row = conn.execute(
        "SELECT plan_json FROM plan_revisions WHERE run_id = ? AND revision = ?",
        (row["run_id"], row["current_revision"]),
    ).fetchone()
    steps: tuple[str, ...] = ()
    if plan_row is not None:
        with contextlib.suppress(ValueError, TypeError):
            steps = tuple(
                str(step["id"]) for step in json.loads(plan_row["plan_json"]).get("steps", ())
            )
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
        sql = "SELECT * FROM runs"
        args: list[Any] = []
        if repo_path is not None:
            sql += " WHERE repo_path = ?"
            args.append(str(repo_path.resolve()))
        sql += " ORDER BY updated_at DESC, created_at DESC LIMIT ?"
        args.append(limit)
        rows = conn.execute(sql, args).fetchall()
        return [_row_to_record(conn, row) for row in rows]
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
                "SELECT * FROM runs WHERE substr(run_id, 1, length(?)) = ? ORDER BY created_at DESC",
                (run_id_or_prefix, run_id_or_prefix),
            ).fetchall()
            if not rows:
                raise LookupError(f"No run matching {run_id_or_prefix!r}")
            exact = [r for r in rows if r["run_id"] == run_id_or_prefix]
            if len(exact) == 1:
                return _row_to_record(conn, exact[0])
            if len(rows) > 1:
                choices = ", ".join(str(r["run_id"])[:12] for r in rows[:5])
                raise LookupError(f"Ambiguous run prefix {run_id_or_prefix!r}: {choices}")
            return _row_to_record(conn, rows[0])

        active_sql = "SELECT * FROM runs WHERE state IN ('preparing', 'running', 'paused')"
        scoped_repo = repo_path or preferred_repo
        if not last and scoped_repo is not None:
            scoped = conn.execute(
                active_sql + " AND repo_path = ? ORDER BY updated_at DESC LIMIT 1",
                (str(scoped_repo.resolve()),),
            ).fetchone()
            if scoped is not None:
                return _row_to_record(conn, scoped)
        if not last and repo_path is None:
            any_active = conn.execute(active_sql + " ORDER BY updated_at DESC LIMIT 1").fetchone()
            if any_active is not None:
                return _row_to_record(conn, any_active)
        if last:
            if scoped_repo is not None:
                scoped_last = conn.execute(
                    "SELECT * FROM runs WHERE repo_path = ? "
                    "ORDER BY updated_at DESC, created_at DESC LIMIT 1",
                    (str(scoped_repo.resolve()),),
                ).fetchone()
                if scoped_last is not None:
                    return _row_to_record(conn, scoped_last)
            if repo_path is None:
                latest = conn.execute(
                    "SELECT * FROM runs ORDER BY updated_at DESC, created_at DESC LIMIT 1"
                ).fetchone()
                return _row_to_record(conn, latest) if latest is not None else None
        return None
    finally:
        conn.close()
