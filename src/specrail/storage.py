"""SQLite WAL persistence and the per-repository cross-process lock.

All writes run on the event-loop thread inside explicit ``BEGIN IMMEDIATE`` transactions.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import sqlite3
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from filelock import FileLock, Timeout

from specrail.schemas import (
    ALLOWED_TRANSITIONS,
    GateResult,
    PauseReason,
    Plan,
    RunState,
    Step,
    UsageEvent,
    VerificationReport,
)

ACTIVE_STATES = (RunState.PREPARING, RunState.RUNNING, RunState.PAUSED)
MAX_EVIDENCE_BYTES = 2 * 1024 * 1024

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id              TEXT PRIMARY KEY,
    request_id          TEXT NOT NULL UNIQUE,
    plan_digest         TEXT NOT NULL,
    repo_path           TEXT NOT NULL,
    branch_name         TEXT NOT NULL,
    worktree_path       TEXT NOT NULL,
    base_commit         TEXT NOT NULL,
    current_commit      TEXT NOT NULL,
    state               TEXT NOT NULL CHECK (state IN ('preparing','running','paused','stopped','succeeded')),
    current_revision    INTEGER NOT NULL DEFAULT 1,
    active_step_index   INTEGER NOT NULL DEFAULT 0,
    pause_reason        TEXT,
    pause_summary       TEXT,
    stop_reason         TEXT,
    worktree_ready      INTEGER NOT NULL DEFAULT 0,
    baseline_tests_json TEXT,
    pending_commit_json TEXT,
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
    step_index              INTEGER NOT NULL,
    assignment_hash         TEXT NOT NULL,
    status                  TEXT NOT NULL CHECK (status IN ('pending','active','completed')),
    failed_attempts         INTEGER NOT NULL DEFAULT 0,
    active_elapsed_s        REAL NOT NULL DEFAULT 0.0,
    budget_extension_s      REAL NOT NULL DEFAULT 0.0,
    accepted_commit         TEXT,
    accepted_tests_json     TEXT,
    changed_paths_json      TEXT,
    pre_edit_evidence_json  TEXT,
    protected_hashes_json   TEXT,
    PRIMARY KEY (run_id, step_id),
    UNIQUE (run_id, step_index)
);

CREATE TABLE IF NOT EXISTS attempts (
    attempt_id          INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id              TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    step_id             TEXT NOT NULL,
    revision            INTEGER NOT NULL,
    assignment_hash     TEXT NOT NULL,
    candidate_hash      TEXT NOT NULL,
    changed_paths_json  TEXT NOT NULL,
    attempt_number      INTEGER NOT NULL,
    outcome             TEXT NOT NULL CHECK (outcome IN ('passed','failed','infra_error','flaky')),
    failure_stage       TEXT,
    summary_json        TEXT NOT NULL,
    diff_file_path      TEXT NOT NULL,
    log_file_path       TEXT NOT NULL,
    created_at          TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_attempts_candidate
    ON attempts (run_id, assignment_hash, candidate_hash);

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
"""


class StorageError(Exception):
    """A persistence rule was violated. Messages are safe to show the planner."""


class RepoLockedError(StorageError):
    pass


class InvalidTransitionError(StorageError):
    pass


def utcnow() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def default_state_dir() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base).expanduser() / "specrail"


def private_dir(path: Path) -> Path:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        path.chmod(0o700)
    return path


def atomic_write(target: Path, data: bytes) -> None:
    private_dir(target.parent)
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as stream:
        tmp = Path(stream.name)
    try:
        with tmp.open("wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)


def write_bounded(target: Path, text: str) -> Path:
    data = text.encode("utf-8", errors="replace")
    if len(data) > MAX_EVIDENCE_BYTES:
        data = data[: MAX_EVIDENCE_BYTES - 64] + b"\n[truncated by specrail]\n"
    atomic_write(target, data)
    return target


class RepoLock:
    """Kernel-enforced lock held for as long as a run in this process owns the repository."""

    def __init__(self, state_dir: Path, repo_path: Path) -> None:
        digest = hashlib.sha256(str(repo_path.resolve()).encode()).hexdigest()
        self.path = private_dir(state_dir / "locks") / f"{digest}.lock"
        self._lock = FileLock(self.path, timeout=0)

    @property
    def held(self) -> bool:
        return self._lock.is_locked

    def acquire(self) -> None:
        if self.held:
            return
        try:
            self._lock.acquire(timeout=0)
        except Timeout as exc:
            raise RepoLockedError(
                "Another SpecRail process owns this repository. Stop that run or wait for it."
            ) from exc

    def release(self) -> None:
        if self.held:
            self._lock.release(force=True)


@dataclass(frozen=True)
class RunRow:
    run_id: str
    request_id: str
    plan_digest: str
    repo_path: Path
    branch_name: str
    worktree_path: Path
    base_commit: str
    current_commit: str
    state: RunState
    current_revision: int
    active_step_index: int
    pause_reason: PauseReason | None
    pause_summary: str | None
    stop_reason: str | None
    worktree_ready: bool
    baseline: VerificationReport | None
    pending_commit: dict[str, Any] | None
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class StepRow:
    step_id: str
    step_index: int
    assignment_hash: str
    status: str
    failed_attempts: int
    active_elapsed_s: float
    budget_extension_s: float
    accepted_commit: str | None
    accepted_tests: frozenset[str]
    changed_paths: tuple[str, ...]
    pre_edit: VerificationReport | None
    protected_hashes: dict[str, str] | None


@dataclass(frozen=True)
class AttemptRow:
    attempt_id: int
    step_id: str
    revision: int
    assignment_hash: str
    candidate_hash: str
    changed_paths: tuple[str, ...]
    attempt_number: int
    result: GateResult
    diff_file_path: Path
    log_file_path: Path


def _run(row: sqlite3.Row) -> RunRow:
    baseline = row["baseline_tests_json"]
    pending = row["pending_commit_json"]
    return RunRow(
        run_id=row["run_id"],
        request_id=row["request_id"],
        plan_digest=row["plan_digest"],
        repo_path=Path(row["repo_path"]),
        branch_name=row["branch_name"],
        worktree_path=Path(row["worktree_path"]),
        base_commit=row["base_commit"],
        current_commit=row["current_commit"],
        state=RunState(row["state"]),
        current_revision=row["current_revision"],
        active_step_index=row["active_step_index"],
        pause_reason=PauseReason(row["pause_reason"]) if row["pause_reason"] else None,
        pause_summary=row["pause_summary"],
        stop_reason=row["stop_reason"],
        worktree_ready=bool(row["worktree_ready"]),
        baseline=VerificationReport.model_validate_json(baseline) if baseline else None,
        pending_commit=json.loads(pending) if pending else None,
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _step(row: sqlite3.Row) -> StepRow:
    pre_edit = row["pre_edit_evidence_json"]
    return StepRow(
        step_id=row["step_id"],
        step_index=row["step_index"],
        assignment_hash=row["assignment_hash"],
        status=row["status"],
        failed_attempts=row["failed_attempts"],
        active_elapsed_s=row["active_elapsed_s"],
        budget_extension_s=row["budget_extension_s"],
        accepted_commit=row["accepted_commit"],
        accepted_tests=frozenset(json.loads(row["accepted_tests_json"] or "[]")),
        changed_paths=tuple(json.loads(row["changed_paths_json"] or "[]")),
        pre_edit=VerificationReport.model_validate_json(pre_edit) if pre_edit else None,
        protected_hashes=(
            json.loads(row["protected_hashes_json"]) if row["protected_hashes_json"] else None
        ),
    )


def _attempt(row: sqlite3.Row) -> AttemptRow:
    return AttemptRow(
        attempt_id=row["attempt_id"],
        step_id=row["step_id"],
        revision=row["revision"],
        assignment_hash=row["assignment_hash"],
        candidate_hash=row["candidate_hash"],
        changed_paths=tuple(json.loads(row["changed_paths_json"])),
        attempt_number=row["attempt_number"],
        result=GateResult.model_validate_json(row["summary_json"]),
        diff_file_path=Path(row["diff_file_path"]),
        log_file_path=Path(row["log_file_path"]),
    )


class Storage:
    def __init__(self, db_path: Path) -> None:
        private_dir(db_path.parent)
        self.db_path = db_path
        self._conn = sqlite3.connect(db_path, autocommit=True, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA synchronous=NORMAL;")
        self._conn.execute("PRAGMA busy_timeout=5000;")
        self._conn.execute("PRAGMA foreign_keys=ON;")
        with self.transaction():
            for statement in SCHEMA.split(";"):
                if statement.strip():
                    self._conn.execute(statement)

    def close(self) -> None:
        self._conn.close()

    @contextlib.contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        if self._conn.in_transaction:
            yield self._conn
            return
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield self._conn
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise
        self._conn.execute("COMMIT")

    def _one(self, sql: str, *args: Any) -> sqlite3.Row | None:
        row: sqlite3.Row | None = self._conn.execute(sql, args).fetchone()
        return row

    # Runs ---------------------------------------------------------------

    def create_run(
        self,
        *,
        run_id: str,
        request_id: str,
        plan_digest: str,
        repo_path: Path,
        branch_name: str,
        worktree_path: Path,
        plan: Plan,
    ) -> RunRow:
        now = utcnow()
        try:
            with self.transaction() as conn:
                conn.execute(
                    """INSERT INTO runs (run_id, request_id, plan_digest, repo_path, branch_name,
                    worktree_path, base_commit, current_commit, state, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'preparing', ?, ?)""",
                    (
                        run_id,
                        request_id,
                        plan_digest,
                        str(repo_path),
                        branch_name,
                        str(worktree_path),
                        plan.base_commit,
                        plan.base_commit,
                        now,
                        now,
                    ),
                )
                self._insert_revision(run_id, 1, plan, "initial plan")
                self._insert_steps(run_id, 0, plan.steps)
        except sqlite3.IntegrityError as exc:
            if self.get_run_by_request(request_id):
                raise StorageError(f"request_id {request_id!r} is already in use") from exc
            raise StorageError(
                "A run is already active for this repository. Stop it or finish it first."
            ) from exc
        run = self.get_run(run_id)
        assert run is not None
        return run

    def get_run(self, run_id: str) -> RunRow | None:
        row = self._one("SELECT * FROM runs WHERE run_id = ?", run_id)
        return _run(row) if row else None

    def require_run(self, run_id: str) -> RunRow:
        run = self.get_run(run_id)
        if run is None:
            raise StorageError(f"Unknown run_id {run_id!r}")
        return run

    def get_run_by_request(self, request_id: str) -> RunRow | None:
        row = self._one("SELECT * FROM runs WHERE request_id = ?", request_id)
        return _run(row) if row else None

    def active_runs(self, repo_path: Path | None = None) -> list[RunRow]:
        sql = "SELECT * FROM runs WHERE state IN ('preparing','running','paused')"
        args: tuple[str, ...] = ()
        if repo_path is not None:
            sql += " AND repo_path = ?"
            args = (str(repo_path),)
        return [_run(r) for r in self._conn.execute(sql + " ORDER BY created_at", args)]

    def set_state(
        self,
        run_id: str,
        state: RunState,
        *,
        pause_reason: PauseReason | None = None,
        pause_summary: str | None = None,
        stop_reason: str | None = None,
    ) -> RunRow:
        with self.transaction() as conn:
            current = self.require_run(run_id).state
            if state not in ALLOWED_TRANSITIONS[current]:
                raise InvalidTransitionError(f"Cannot move a {current} run to {state}")
            if (state == RunState.PAUSED) != (pause_reason is not None):
                raise InvalidTransitionError("A pause reason is required exactly when pausing")
            conn.execute(
                """UPDATE runs SET state = ?, pause_reason = ?, pause_summary = ?,
                stop_reason = COALESCE(?, stop_reason), updated_at = ? WHERE run_id = ?""",
                (
                    state.value,
                    pause_reason.value if pause_reason else None,
                    pause_summary if state == RunState.PAUSED else None,
                    stop_reason,
                    utcnow(),
                    run_id,
                ),
            )
        return self.require_run(run_id)

    def update_run(self, run_id: str, **fields: object) -> None:
        allowed = {
            "current_commit",
            "active_step_index",
            "current_revision",
            "worktree_ready",
            "baseline_tests_json",
            "pending_commit_json",
        }
        if not fields or not set(fields) <= allowed:
            raise ValueError(f"Unsupported run fields: {sorted(set(fields) - allowed)}")
        assignments = ", ".join(f"{name} = ?" for name in fields)
        with self.transaction() as conn:
            conn.execute(
                f"UPDATE runs SET {assignments}, updated_at = ? WHERE run_id = ?",
                (*fields.values(), utcnow(), run_id),
            )

    # Plans and steps ----------------------------------------------------

    def _insert_revision(self, run_id: str, revision: int, plan: Plan, reason: str) -> None:
        self._conn.execute(
            "INSERT INTO plan_revisions VALUES (?, ?, ?, ?, ?)",
            (run_id, revision, plan.model_dump_json(), reason, utcnow()),
        )

    def _insert_steps(self, run_id: str, start: int, steps: tuple[Step, ...]) -> None:
        self._conn.executemany(
            """INSERT INTO step_states (run_id, step_id, step_index, assignment_hash, status)
            VALUES (?, ?, ?, ?, 'pending')""",
            [
                (run_id, step.id, start + offset, step.assignment_hash())
                for offset, step in enumerate(steps)
            ],
        )

    def get_plan(self, run_id: str, revision: int | None = None) -> Plan:
        if revision is None:
            revision = self.require_run(run_id).current_revision
        row = self._one(
            "SELECT plan_json FROM plan_revisions WHERE run_id = ? AND revision = ?",
            run_id,
            revision,
        )
        if row is None:
            raise StorageError(f"Run {run_id!r} has no revision {revision}")
        return Plan.model_validate_json(row["plan_json"])

    def revise_plan(
        self,
        run_id: str,
        *,
        expected_revision: int,
        plan: Plan,
        reason: str,
        reset_active: bool,
    ) -> int:
        """Replace unfinished step rows and record the revision in one transaction.

        Step identity is the plan index, so renaming the active step migrates its row and
        keeps attempt history. Attempts are keyed by assignment hash, which ignores IDs.
        """
        with self.transaction() as conn:
            run = self.require_run(run_id)
            if run.current_revision != expected_revision:
                raise StorageError(
                    f"Stale revision {expected_revision}; current is {run.current_revision}"
                )
            index = run.active_step_index
            active = self._one(
                "SELECT * FROM step_states WHERE run_id = ? AND step_index = ?", run_id, index
            )
            conn.execute(
                "DELETE FROM step_states WHERE run_id = ? AND step_index > ?", (run_id, index)
            )
            new_active = plan.steps[index]
            if active is not None and not reset_active:
                conn.execute(
                    """UPDATE step_states SET step_id = ?, assignment_hash = ?
                    WHERE run_id = ? AND step_index = ?""",
                    (new_active.id, new_active.assignment_hash(), run_id, index),
                )
            else:
                conn.execute(
                    "DELETE FROM step_states WHERE run_id = ? AND step_index = ?", (run_id, index)
                )
                self._insert_steps(run_id, index, (new_active,))
            self._insert_steps(run_id, index + 1, plan.steps[index + 1 :])
            revision = run.current_revision + 1
            self._insert_revision(run_id, revision, plan, reason)
            conn.execute(
                "UPDATE runs SET current_revision = ?, updated_at = ? WHERE run_id = ?",
                (revision, utcnow(), run_id),
            )
        return revision

    def steps(self, run_id: str) -> list[StepRow]:
        rows = self._conn.execute(
            "SELECT * FROM step_states WHERE run_id = ? ORDER BY step_index", (run_id,)
        )
        return [_step(r) for r in rows]

    def step_at(self, run_id: str, index: int) -> StepRow:
        row = self._one(
            "SELECT * FROM step_states WHERE run_id = ? AND step_index = ?", run_id, index
        )
        if row is None:
            raise StorageError(f"Run {run_id!r} has no step at index {index}")
        return _step(row)

    def update_step(self, run_id: str, index: int, **fields: object) -> None:
        allowed = {
            "status",
            "failed_attempts",
            "active_elapsed_s",
            "budget_extension_s",
            "accepted_commit",
            "accepted_tests_json",
            "changed_paths_json",
            "pre_edit_evidence_json",
            "protected_hashes_json",
        }
        if not fields or not set(fields) <= allowed:
            raise ValueError(f"Unsupported step fields: {sorted(set(fields) - allowed)}")
        assignments = ", ".join(f"{name} = ?" for name in fields)
        with self.transaction() as conn:
            conn.execute(
                f"UPDATE step_states SET {assignments} WHERE run_id = ? AND step_index = ?",
                (*fields.values(), run_id, index),
            )

    def add_elapsed(self, run_id: str, index: int, seconds: float) -> None:
        with self.transaction() as conn:
            conn.execute(
                """UPDATE step_states SET active_elapsed_s = active_elapsed_s + ?
                WHERE run_id = ? AND step_index = ?""",
                (max(seconds, 0.0), run_id, index),
            )

    def complete_step(
        self,
        run_id: str,
        index: int,
        *,
        commit: str,
        accepted_tests: frozenset[str],
        changed_paths: list[str],
    ) -> None:
        """Finish a commit atomically: checkpoint, step status, cursor and pending record."""
        with self.transaction() as conn:
            conn.execute(
                """UPDATE step_states SET status = 'completed', accepted_commit = ?,
                accepted_tests_json = ?, changed_paths_json = ?
                WHERE run_id = ? AND step_index = ?""",
                (
                    commit,
                    json.dumps(sorted(accepted_tests)),
                    json.dumps(sorted(changed_paths)),
                    run_id,
                    index,
                ),
            )
            conn.execute(
                """UPDATE runs SET current_commit = ?, active_step_index = ?,
                pending_commit_json = NULL, updated_at = ? WHERE run_id = ?""",
                (commit, index + 1, utcnow(), run_id),
            )

    # Attempts and usage -------------------------------------------------

    def add_attempt(
        self,
        *,
        run_id: str,
        step_id: str,
        revision: int,
        assignment_hash: str,
        candidate_hash: str,
        changed_paths: list[str],
        result: GateResult,
        diff_file_path: Path,
        log_file_path: Path,
        failed_count: int,
    ) -> AttemptRow:
        with self.transaction() as conn:
            cursor = conn.execute(
                """INSERT INTO attempts (run_id, step_id, revision, assignment_hash,
                candidate_hash, changed_paths_json, attempt_number, outcome, failure_stage,
                summary_json, diff_file_path, log_file_path, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    run_id,
                    step_id,
                    revision,
                    assignment_hash,
                    candidate_hash,
                    json.dumps(sorted(changed_paths)),
                    failed_count if result.outcome == "failed" else 0,
                    result.outcome,
                    None if result.outcome == "passed" else result.stage,
                    result.model_dump_json(),
                    str(diff_file_path),
                    str(log_file_path),
                    utcnow(),
                ),
            )
            conn.execute(
                """UPDATE step_states SET failed_attempts = ?
                WHERE run_id = ? AND step_id = ?""",
                (failed_count, run_id, step_id),
            )
        row = self._one("SELECT * FROM attempts WHERE attempt_id = ?", cursor.lastrowid)
        assert row is not None
        return _attempt(row)

    def find_attempt(
        self, run_id: str, assignment_hash: str, candidate_hash: str
    ) -> AttemptRow | None:
        row = self._one(
            """SELECT * FROM attempts WHERE run_id = ? AND assignment_hash = ?
            AND candidate_hash = ? AND outcome IN ('passed', 'failed')
            ORDER BY attempt_id DESC LIMIT 1""",
            run_id,
            assignment_hash,
            candidate_hash,
        )
        return _attempt(row) if row else None

    def attempts(self, run_id: str, assignment_hash: str | None = None) -> list[AttemptRow]:
        sql, args = "SELECT * FROM attempts WHERE run_id = ?", [run_id]
        if assignment_hash is not None:
            sql += " AND assignment_hash = ?"
            args.append(assignment_hash)
        return [_attempt(r) for r in self._conn.execute(sql + " ORDER BY attempt_id", args)]

    def failed_count(self, run_id: str, assignment_hash: str) -> int:
        row = self._one(
            """SELECT COUNT(*) AS n FROM attempts WHERE run_id = ? AND assignment_hash = ?
            AND outcome = 'failed'""",
            run_id,
            assignment_hash,
        )
        return int(row["n"]) if row else 0

    def add_usage(self, run_id: str, step_id: str | None, event: UsageEvent) -> None:
        with self.transaction() as conn:
            conn.execute(
                """INSERT INTO usage_events (run_id, step_id, model_id, prompt_tokens,
                completion_tokens, tool_calls, duration_ms, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    run_id,
                    step_id,
                    event.model_id,
                    event.prompt_tokens,
                    event.completion_tokens,
                    event.tool_calls,
                    event.duration_ms,
                    utcnow(),
                ),
            )

    def usage_totals(self, run_id: str) -> dict[str, int]:
        row = self._one(
            """SELECT COUNT(*) AS turns, COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
            COALESCE(SUM(completion_tokens), 0) AS completion_tokens,
            COALESCE(SUM(tool_calls), 0) AS tool_calls,
            COALESCE(SUM(duration_ms), 0) AS duration_ms
            FROM usage_events WHERE run_id = ?""",
            run_id,
        )
        assert row is not None
        return {key: int(row[key]) for key in row.keys()}  # noqa: SIM118
