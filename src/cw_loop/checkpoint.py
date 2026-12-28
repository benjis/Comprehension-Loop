from __future__ import annotations

import fcntl
import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path

from cw_loop.git_ops import resolve_git_common_dir
from cw_loop.scope import PlannedSlice

CHECKPOINT_DIR_NAME = "cw-loop"
CHECKPOINT_LOGS_DIR_NAME = "logs"
CHECKPOINT_DB_FILE_NAME = "runs.sqlite3"
SQLITE_CONNECT_TIMEOUT_SECONDS = 30.0
SQLITE_BUSY_TIMEOUT_MS = 5000
SCHEMA_VERSION = "1"


class RunStatus(str, Enum):
    RUNNING = "running"
    PAUSED = "paused"
    COMPLETED = "completed"
    ABORTED = "aborted"
    FAILED = "failed"


class SliceStatus(str, Enum):
    PENDING = "pending"
    DESIGNING = "designing"
    AWAITING_DESIGN_APPROVAL = "awaiting_design_approval"
    DESIGN_APPROVED = "design_approved"
    BUILDING = "building"
    COMPLETED = "completed"
    SKIPPED = "skipped"
    FAILED = "failed"


RESUMABLE_RUN_STATUSES = frozenset({RunStatus.PAUSED, RunStatus.RUNNING})


@dataclass(frozen=True)
class SliceState:
    slice_id: str
    order_index: int
    blocked_by: tuple[str, ...]
    status: SliceStatus
    design_attempts: int
    build_attempts: int
    worktree_path: str | None
    slice_branch: str | None
    base_commit: str | None
    merged_commit: str | None
    design_snapshot: str | None
    last_feedback: str | None
    error_code: str | None
    error_message: str | None
    log_path: str | None = None
    conflict_merged: bool = False


@dataclass(frozen=True)
class RunState:
    run_id: str
    repo_root: Path
    run_branch: str
    agent_cmd: str
    status: RunStatus
    slices: tuple[SliceState, ...]
    created_at: str = ""
    updated_at: str = ""


class CheckpointError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@contextmanager
def acquire_run_lock(repo_root: Path, run_id: str) -> Iterator[None]:
    lock_file_path = resolve_run_lock_path(repo_root, run_id)
    lock_file_path.parent.mkdir(parents=True, exist_ok=True)
    lock_handle = lock_file_path.open("a+", encoding="utf-8")
    try:
        try:
            # GOTCHA: POSIX flock is per open file description, protecting both cross-process and in-process re-entry.
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise CheckpointError(
                "RUN_LOCKED",
                f"Run '{run_id}' is currently active in another process.",
            ) from error
        yield
    finally:
        try:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        lock_handle.close()


def create_run_checkpoint(
    repo_root: Path,
    run_id: str,
    run_branch: str,
    agent_cmd: str,
    queued_slices: tuple[PlannedSlice, ...],
) -> RunState:
    now_iso = current_utc_timestamp()
    connection = open_checkpoint_connection(repo_root)
    try:
        with connection:
            connection.execute(
                """
                INSERT INTO runs (
                    run_id, repo_root, run_branch, agent_cmd, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    str(repo_root.resolve()),
                    run_branch,
                    agent_cmd,
                    RunStatus.RUNNING.value,
                    now_iso,
                    now_iso,
                ),
            )
            initial_slice_states: list[SliceState] = []
            for order_index, planned_slice in enumerate(queued_slices):
                blocked_by_json = json.dumps(list(planned_slice.blocked_by))
                log_path_text = str(resolve_slice_log_path(repo_root, run_id, planned_slice.slice_id))
                connection.execute(
                    """
                    INSERT INTO slice_states (
                        run_id, slice_id, order_index, blocked_by_json, status,
                        design_attempts, build_attempts, worktree_path, slice_branch, base_commit,
                        merged_commit, design_snapshot, last_feedback, error_code, error_message,
                        log_path, conflict_merged
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        run_id,
                        planned_slice.slice_id,
                        order_index,
                        blocked_by_json,
                        SliceStatus.PENDING.value,
                        0,
                        0,
                        None,
                        None,
                        None,
                        None,
                        None,
                        None,
                        None,
                        None,
                        log_path_text,
                        0,
                    ),
                )
                initial_slice_states.append(
                    SliceState(
                        slice_id=planned_slice.slice_id,
                        order_index=order_index,
                        blocked_by=planned_slice.blocked_by,
                        status=SliceStatus.PENDING,
                        design_attempts=0,
                        build_attempts=0,
                        worktree_path=None,
                        slice_branch=None,
                        base_commit=None,
                        merged_commit=None,
                        design_snapshot=None,
                        last_feedback=None,
                        error_code=None,
                        error_message=None,
                        log_path=log_path_text,
                        conflict_merged=False,
                    )
                )
    finally:
        connection.close()

    return RunState(
        run_id=run_id,
        repo_root=repo_root.resolve(),
        run_branch=run_branch,
        agent_cmd=agent_cmd,
        status=RunStatus.RUNNING,
        slices=tuple(initial_slice_states),
        created_at=now_iso,
        updated_at=now_iso,
    )


def load_run_checkpoint(repo_root: Path, run_id: str | None = None) -> RunState:
    db_path = resolve_checkpoint_db_path(repo_root)
    if not db_path.is_file():
        if run_id is not None:
            raise CheckpointError("RUN_NOT_FOUND", f"Run '{run_id}' was not found for this repository.")
        raise CheckpointError("NO_RESUMABLE_RUN", "No paused or interrupted run found for this repository.")

    connection = open_checkpoint_connection(repo_root)
    try:
        if run_id is not None:
            run_row = fetch_run_row_by_id(connection, run_id)
            if run_row is None:
                raise CheckpointError("RUN_NOT_FOUND", f"Run '{run_id}' was not found for this repository.")
            run_status = RunStatus(str(run_row["status"]))
            if run_status not in RESUMABLE_RUN_STATUSES:
                raise CheckpointError(
                    "RUN_NOT_RESUMABLE",
                    f"Run '{run_id}' has status '{run_status.value}' and cannot be resumed.",
                )
            slice_states = fetch_slice_states(connection, run_id)
            return build_run_state(run_row, slice_states)

        candidate_rows = fetch_resumable_run_rows(connection)
        if len(candidate_rows) == 0:
            raise CheckpointError("NO_RESUMABLE_RUN", "No paused or interrupted run found for this repository.")

        saw_locked_run = False
        for candidate_row in candidate_rows:
            candidate_run_id = str(candidate_row["run_id"])
            if is_run_currently_locked(repo_root, candidate_run_id):
                saw_locked_run = True
                continue
            slice_states = fetch_slice_states(connection, candidate_run_id)
            return build_run_state(candidate_row, slice_states)

        if saw_locked_run:
            raise CheckpointError(
                "RUN_LOCKED",
                "All paused or interrupted runs for this repository are currently active in another process.",
            )
        raise CheckpointError("NO_RESUMABLE_RUN", "No paused or interrupted run found for this repository.")
    finally:
        connection.close()


def load_run_state_readonly(repo_root: Path, run_id: str | None = None) -> RunState | None:
    db_path = resolve_checkpoint_db_path(repo_root)
    if not db_path.is_file():
        if run_id is not None:
            raise CheckpointError("RUN_NOT_FOUND", f"Run '{run_id}' was not found for this repository.")
        return None

    can_use_immutable = not has_any_active_run_lock(repo_root)
    connection = open_readonly_checkpoint_connection(repo_root, can_use_immutable)
    try:
        if run_id is not None:
            run_row = fetch_run_row_by_id(connection, run_id)
            if run_row is None:
                raise CheckpointError("RUN_NOT_FOUND", f"Run '{run_id}' was not found for this repository.")
            slice_states = fetch_slice_states_readonly(connection, repo_root, run_id)
            return build_run_state(run_row, slice_states)

        run_row = fetch_latest_run_row(connection)
        if run_row is None:
            return None
        latest_run_id = str(run_row["run_id"])
        slice_states = fetch_slice_states_readonly(connection, repo_root, latest_run_id)
        return build_run_state(run_row, slice_states)
    finally:
        connection.close()


def list_runs_readonly(repo_root: Path) -> tuple[RunState, ...]:
    db_path = resolve_checkpoint_db_path(repo_root)
    if not db_path.is_file():
        return ()

    can_use_immutable = not has_any_active_run_lock(repo_root)
    connection = open_readonly_checkpoint_connection(repo_root, can_use_immutable)
    try:
        run_rows = fetch_all_run_rows(connection)
        states: list[RunState] = []
        for run_row in run_rows:
            run_id = str(run_row["run_id"])
            slice_states = fetch_slice_states_readonly(connection, repo_root, run_id)
            states.append(build_run_state(run_row, slice_states))
        return tuple(states)
    finally:
        connection.close()


def open_readonly_checkpoint_connection(
    repo_root: Path,
    allow_immutable_fallback: bool,
) -> sqlite3.Connection:
    db_path = resolve_checkpoint_db_path(repo_root)
    readonly_uri = f"{db_path.resolve().as_uri()}?mode=ro"
    connection: sqlite3.Connection | None = None
    try:
        connection = sqlite3.connect(readonly_uri, uri=True, timeout=SQLITE_CONNECT_TIMEOUT_SECONDS)
        connection.row_factory = sqlite3.Row
        connection.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS};")
        connection.execute("PRAGMA query_only=ON;")
        # Trigger a lightweight read so WAL sidecar permission errors surface here instead of later.
        connection.execute("SELECT name FROM sqlite_master WHERE type = 'table' LIMIT 1").fetchall()
        return connection
    except sqlite3.OperationalError as error:
        if connection is not None:
            connection.close()
        if not allow_immutable_fallback:
            raise CheckpointError(
                "CHECKPOINT_READ_FAILED",
                f"Failed to open checkpoint database read-only: {error}",
            ) from error
        immutable_uri = f"{db_path.resolve().as_uri()}?mode=ro&immutable=1"
        fallback_connection: sqlite3.Connection | None = None
        try:
            fallback_connection = sqlite3.connect(
                immutable_uri,
                uri=True,
                timeout=SQLITE_CONNECT_TIMEOUT_SECONDS,
            )
            fallback_connection.row_factory = sqlite3.Row
            fallback_connection.execute("PRAGMA query_only=ON;")
            return fallback_connection
        except sqlite3.Error as fallback_error:
            if fallback_connection is not None:
                fallback_connection.close()
            raise CheckpointError(
                "CHECKPOINT_READ_FAILED",
                f"Failed to open checkpoint database read-only: {fallback_error}",
            ) from fallback_error


def save_slice_checkpoint(repo_root: Path, run_id: str, slice_state: SliceState) -> None:
    if slice_state.conflict_merged:
        conflict_merged_flag = 1
    else:
        conflict_merged_flag = 0
    now_iso = current_utc_timestamp()
    connection = open_checkpoint_connection(repo_root)
    try:
        with connection:
            connection.execute(
                """
                UPDATE slice_states
                SET status = ?,
                    design_attempts = ?,
                    build_attempts = ?,
                    worktree_path = ?,
                    slice_branch = ?,
                    base_commit = ?,
                    merged_commit = ?,
                    design_snapshot = ?,
                    last_feedback = ?,
                    error_code = ?,
                    error_message = ?,
                    log_path = ?,
                    conflict_merged = ?
                WHERE run_id = ? AND slice_id = ?
                """,
                (
                    slice_state.status.value,
                    slice_state.design_attempts,
                    slice_state.build_attempts,
                    slice_state.worktree_path,
                    slice_state.slice_branch,
                    slice_state.base_commit,
                    slice_state.merged_commit,
                    slice_state.design_snapshot,
                    slice_state.last_feedback,
                    slice_state.error_code,
                    slice_state.error_message,
                    slice_state.log_path,
                    conflict_merged_flag,
                    run_id,
                    slice_state.slice_id,
                ),
            )
            connection.execute(
                "UPDATE runs SET updated_at = ? WHERE run_id = ?",
                (now_iso, run_id),
            )
    finally:
        connection.close()


def save_run_status(
    repo_root: Path,
    run_id: str,
    status: RunStatus,
    agent_cmd: str | None = None,
) -> None:
    now_iso = current_utc_timestamp()
    connection = open_checkpoint_connection(repo_root)
    try:
        with connection:
            if agent_cmd is not None:
                connection.execute(
                    "UPDATE runs SET status = ?, agent_cmd = ?, updated_at = ? WHERE run_id = ?",
                    (status.value, agent_cmd, now_iso, run_id),
                )
            else:
                connection.execute(
                    "UPDATE runs SET status = ?, updated_at = ? WHERE run_id = ?",
                    (status.value, now_iso, run_id),
                )
    finally:
        connection.close()


def open_checkpoint_connection(repo_root: Path) -> sqlite3.Connection:
    db_path = resolve_checkpoint_db_path(repo_root)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(db_path), timeout=SQLITE_CONNECT_TIMEOUT_SECONDS)
    connection.row_factory = sqlite3.Row
    connection.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS};")
    connection.execute("PRAGMA journal_mode=WAL;")
    connection.execute("PRAGMA foreign_keys=ON;")
    initialize_checkpoint_schema(connection)
    return connection


def initialize_checkpoint_schema(connection: sqlite3.Connection) -> None:
    with connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )
        connection.execute(
            "INSERT OR IGNORE INTO meta (key, value) VALUES ('schema_version', ?)",
            (SCHEMA_VERSION,),
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS runs (
                run_id TEXT PRIMARY KEY,
                repo_root TEXT NOT NULL,
                run_branch TEXT NOT NULL,
                agent_cmd TEXT NOT NULL,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS slice_states (
                run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
                slice_id TEXT NOT NULL,
                order_index INTEGER NOT NULL,
                blocked_by_json TEXT NOT NULL,
                status TEXT NOT NULL,
                design_attempts INTEGER NOT NULL DEFAULT 0,
                build_attempts INTEGER NOT NULL DEFAULT 0,
                worktree_path TEXT,
                slice_branch TEXT,
                base_commit TEXT,
                merged_commit TEXT,
                design_snapshot TEXT,
                last_feedback TEXT,
                error_code TEXT,
                error_message TEXT,
                log_path TEXT,
                conflict_merged INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (run_id, slice_id)
            )
            """
        )
        ensure_slice_states_columns(connection)


def ensure_slice_states_columns(connection: sqlite3.Connection) -> None:
    rows = connection.execute("PRAGMA table_info(slice_states)").fetchall()
    existing_columns: set[str] = set()
    for row in rows:
        existing_columns.add(str(row["name"]))
    if "build_attempts" not in existing_columns:
        connection.execute(
            "ALTER TABLE slice_states ADD COLUMN build_attempts INTEGER NOT NULL DEFAULT 0"
        )
    if "log_path" not in existing_columns:
        connection.execute(
            "ALTER TABLE slice_states ADD COLUMN log_path TEXT"
        )
    if "conflict_merged" not in existing_columns:
        connection.execute(
            "ALTER TABLE slice_states ADD COLUMN conflict_merged INTEGER NOT NULL DEFAULT 0"
        )


def resolve_slice_log_path(repo_root: Path, run_id: str, slice_id: str) -> Path:
    common_dir = resolve_git_common_dir(repo_root)
    return common_dir / CHECKPOINT_DIR_NAME / CHECKPOINT_LOGS_DIR_NAME / run_id / f"{slice_id}.log"


def resolve_checkpoint_db_path(repo_root: Path) -> Path:
    common_dir = resolve_git_common_dir(repo_root)
    return common_dir / CHECKPOINT_DIR_NAME / CHECKPOINT_DB_FILE_NAME


def resolve_run_lock_path(repo_root: Path, run_id: str) -> Path:
    common_dir = resolve_git_common_dir(repo_root)
    return common_dir / CHECKPOINT_DIR_NAME / f"{run_id}.lock"


def is_run_currently_locked(repo_root: Path, run_id: str) -> bool:
    lock_file_path = resolve_run_lock_path(repo_root, run_id)
    if not lock_file_path.is_file():
        return False
    try:
        lock_handle = lock_file_path.open("rb")
    except OSError:
        return False
    try:
        try:
            # GOTCHA: Shared non-blocking flock probes an active LOCK_EX without opening the lock file for writing.
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)
        return False
    finally:
        lock_handle.close()


def has_any_active_run_lock(repo_root: Path) -> bool:
    common_dir = resolve_git_common_dir(repo_root)
    checkpoint_dir = common_dir / CHECKPOINT_DIR_NAME
    if not checkpoint_dir.is_dir():
        return False
    try:
        entries = list(checkpoint_dir.iterdir())
    except OSError:
        return False
    for entry in entries:
        if entry.suffix == ".lock" and entry.is_file():
            candidate_run_id = entry.stem
            if is_run_currently_locked(repo_root, candidate_run_id):
                return True
    return False


def fetch_run_row_by_id(connection: sqlite3.Connection, run_id: str) -> sqlite3.Row | None:
    cursor = connection.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,))
    return cursor.fetchone()


def fetch_latest_run_row(connection: sqlite3.Connection) -> sqlite3.Row | None:
    cursor = connection.execute(
        """
        SELECT * FROM runs
        ORDER BY updated_at DESC, rowid DESC
        LIMIT 1
        """
    )
    return cursor.fetchone()


def fetch_all_run_rows(connection: sqlite3.Connection) -> list[sqlite3.Row]:
    cursor = connection.execute(
        """
        SELECT * FROM runs
        ORDER BY updated_at DESC, rowid DESC
        """
    )
    return list(cursor.fetchall())


def fetch_resumable_run_rows(connection: sqlite3.Connection) -> list[sqlite3.Row]:
    cursor = connection.execute(
        """
        SELECT * FROM runs
        WHERE status IN (?, ?)
        ORDER BY updated_at DESC, rowid DESC
        """,
        (RunStatus.PAUSED.value, RunStatus.RUNNING.value),
    )
    return list(cursor.fetchall())


def fetch_slice_states(connection: sqlite3.Connection, run_id: str) -> tuple[SliceState, ...]:
    cursor = connection.execute(
        """
        SELECT * FROM slice_states
        WHERE run_id = ?
        ORDER BY order_index ASC
        """,
        (run_id,),
    )
    rows = cursor.fetchall()
    states: list[SliceState] = []
    for row in rows:
        raw_blocked_by = json.loads(str(row["blocked_by_json"]))
        blocked_by = tuple(str(item) for item in raw_blocked_by)
        is_conflict_merged = int(row["conflict_merged"]) != 0
        slice_state = SliceState(
            slice_id=str(row["slice_id"]),
            order_index=int(row["order_index"]),
            blocked_by=blocked_by,
            status=SliceStatus(str(row["status"])),
            design_attempts=int(row["design_attempts"]),
            build_attempts=int(row["build_attempts"]),
            worktree_path=row["worktree_path"],
            slice_branch=row["slice_branch"],
            base_commit=row["base_commit"],
            merged_commit=row["merged_commit"],
            design_snapshot=row["design_snapshot"],
            last_feedback=row["last_feedback"],
            error_code=row["error_code"],
            error_message=row["error_message"],
            log_path=row["log_path"],
            conflict_merged=is_conflict_merged,
        )
        states.append(slice_state)
    return tuple(states)


def fetch_slice_states_readonly(
    connection: sqlite3.Connection,
    repo_root: Path,
    run_id: str,
) -> tuple[SliceState, ...]:
    cursor = connection.execute(
        """
        SELECT * FROM slice_states
        WHERE run_id = ?
        ORDER BY order_index ASC
        """,
        (run_id,),
    )
    rows = cursor.fetchall()
    states: list[SliceState] = []
    for row in rows:
        column_names = set(row.keys())
        slice_id = str(row["slice_id"])
        raw_blocked_by = json.loads(str(row["blocked_by_json"]))
        blocked_by = tuple(str(item) for item in raw_blocked_by)

        if "build_attempts" in column_names and row["build_attempts"] is not None:
            build_attempts = int(row["build_attempts"])
        else:
            build_attempts = 0

        if "conflict_merged" in column_names and row["conflict_merged"] is not None:
            is_conflict_merged = int(row["conflict_merged"]) != 0
        else:
            is_conflict_merged = False

        if "log_path" in column_names and row["log_path"] is not None and str(row["log_path"]).strip() != "":
            log_path_text = str(row["log_path"])
        else:
            log_path_text = str(resolve_slice_log_path(repo_root, run_id, slice_id))

        slice_state = SliceState(
            slice_id=slice_id,
            order_index=int(row["order_index"]),
            blocked_by=blocked_by,
            status=SliceStatus(str(row["status"])),
            design_attempts=int(row["design_attempts"]),
            build_attempts=build_attempts,
            worktree_path=row["worktree_path"],
            slice_branch=row["slice_branch"],
            base_commit=row["base_commit"],
            merged_commit=row["merged_commit"],
            design_snapshot=row["design_snapshot"],
            last_feedback=row["last_feedback"],
            error_code=row["error_code"],
            error_message=row["error_message"],
            log_path=log_path_text,
            conflict_merged=is_conflict_merged,
        )
        states.append(slice_state)
    return tuple(states)


def build_run_state(run_row: sqlite3.Row, slice_states: tuple[SliceState, ...]) -> RunState:
    column_names = set(run_row.keys())
    if "created_at" in column_names and run_row["created_at"] is not None:
        created_at = str(run_row["created_at"])
    else:
        created_at = ""
    if "updated_at" in column_names and run_row["updated_at"] is not None:
        updated_at = str(run_row["updated_at"])
    else:
        updated_at = ""
    return RunState(
        run_id=str(run_row["run_id"]),
        repo_root=Path(str(run_row["repo_root"])),
        run_branch=str(run_row["run_branch"]),
        agent_cmd=str(run_row["agent_cmd"]),
        status=RunStatus(str(run_row["status"])),
        slices=slice_states,
        created_at=created_at,
        updated_at=updated_at,
    )


def current_utc_timestamp() -> str:
    return datetime.now(timezone.utc).isoformat()
