"""SQLite schema and typed row decoders. All mutations live in storage."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from specrail.schemas import (
    GateResult,
    PauseReason,
    RunState,
    VerificationReport,
)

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


def decode_run(row: sqlite3.Row) -> RunRow:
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


def decode_step(row: sqlite3.Row) -> StepRow:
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


def decode_attempt(row: sqlite3.Row) -> AttemptRow:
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
