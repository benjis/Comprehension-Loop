from __future__ import annotations

import sqlite3
import subprocess
from pathlib import Path

import pytest

from cw_loop.checkpoint import (
    CheckpointError,
    RunStatus,
    SliceState,
    SliceStatus,
    acquire_run_lock,
    create_run_checkpoint,
    is_run_currently_locked,
    list_runs_readonly,
    load_run_checkpoint,
    load_run_state_readonly,
    resolve_slice_log_path,
    save_run_status,
    save_slice_checkpoint,
)
from cw_loop.git_ops import resolve_git_common_dir
from cw_loop.scope import PlannedSlice, SliceClassification


def init_git_repo(repo_root: Path) -> None:
    subprocess.run(["git", "init", "-b", "main", str(repo_root)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo_root), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo_root), "config", "user.name", "Test User"], check=True)
    (repo_root / "README.md").write_text("# Demo\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo_root), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo_root), "commit", "-m", "init"], check=True, capture_output=True)


def test_checkpoint_create_load_update_and_git_clean(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    init_git_repo(repo_root)

    queued_slices = (
        PlannedSlice(slice_id="slice-01", blocked_by=(), classification=SliceClassification.PENDING),
        PlannedSlice(slice_id="slice-02", blocked_by=("slice-01",), classification=SliceClassification.PENDING),
    )
    created = create_run_checkpoint(
        repo_root=repo_root,
        run_id="20261229-090000-aaa111",
        run_branch="cw-loop/run-20261229-090000-aaa111",
        agent_cmd="python3 stub.py",
        queued_slices=queued_slices,
    )

    assert created.status == RunStatus.RUNNING
    assert len(created.slices) == 2
    assert created.slices[0].status == SliceStatus.PENDING
    assert created.slices[0].build_attempts == 0
    assert created.slices[0].conflict_merged is False
    expected_log_path = resolve_slice_log_path(repo_root, created.run_id, "slice-01")
    assert created.slices[0].log_path == str(expected_log_path)
    assert expected_log_path.parent.parent.name == "logs"
    assert created.slices[1].blocked_by == ("slice-01",)

    common_dir = resolve_git_common_dir(repo_root)
    db_path = common_dir / "cw-loop" / "runs.sqlite3"
    assert db_path.is_file()

    git_status = subprocess.check_output(
        ["git", "-C", str(repo_root), "status", "--porcelain"],
        text=True,
    )
    assert git_status.strip() == ""

    updated_slice = SliceState(
        slice_id="slice-01",
        order_index=0,
        blocked_by=(),
        status=SliceStatus.AWAITING_DESIGN_APPROVAL,
        design_attempts=2,
        build_attempts=1,
        worktree_path="/tmp/wt/slice-01",
        slice_branch="cw-loop/work-run-slice-01",
        base_commit="abc123",
        merged_commit=None,
        design_snapshot="# Design 01\n\nDetails.\n",
        last_feedback="add edge cases",
        error_code=None,
        error_message=None,
        log_path=str(expected_log_path),
        conflict_merged=True,
    )
    save_slice_checkpoint(repo_root, created.run_id, updated_slice)
    save_run_status(repo_root, created.run_id, RunStatus.PAUSED, agent_cmd="python3 stub2.py")

    reloaded = load_run_checkpoint(repo_root, created.run_id)
    assert reloaded.status == RunStatus.PAUSED
    assert reloaded.agent_cmd == "python3 stub2.py"
    assert reloaded.slices[0].status == SliceStatus.AWAITING_DESIGN_APPROVAL
    assert reloaded.slices[0].design_attempts == 2
    assert reloaded.slices[0].build_attempts == 1
    assert reloaded.slices[0].design_snapshot == "# Design 01\n\nDetails.\n"
    assert reloaded.slices[0].last_feedback == "add edge cases"
    assert reloaded.slices[0].log_path == str(expected_log_path)
    assert reloaded.slices[0].conflict_merged is True


def test_checkpoint_load_latest_resumable_and_error_cases(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    init_git_repo(repo_root)

    with pytest.raises(CheckpointError) as empty_err:
        load_run_checkpoint(repo_root, None)
    assert empty_err.value.code == "NO_RESUMABLE_RUN"

    with pytest.raises(CheckpointError) as missing_err:
        load_run_checkpoint(repo_root, "nonexistent-run")
    assert missing_err.value.code == "RUN_NOT_FOUND"

    queued = (PlannedSlice(slice_id="slice-01", blocked_by=(), classification=SliceClassification.PENDING),)
    first = create_run_checkpoint(repo_root, "run-1", "cw-loop/run-1", "echo 1", queued)
    save_run_status(repo_root, first.run_id, RunStatus.COMPLETED)

    with pytest.raises(CheckpointError) as completed_err:
        load_run_checkpoint(repo_root, first.run_id)
    assert completed_err.value.code == "RUN_NOT_RESUMABLE"

    second = create_run_checkpoint(repo_root, "run-2", "cw-loop/run-2", "echo 2", queued)
    save_run_status(repo_root, second.run_id, RunStatus.PAUSED)

    third = create_run_checkpoint(repo_root, "run-3", "cw-loop/run-3", "echo 3", queued)
    latest_resumable = load_run_checkpoint(repo_root, None)
    assert latest_resumable.run_id == third.run_id
    assert latest_resumable.status == RunStatus.RUNNING


def test_checkpoint_run_lock_prevents_concurrent_reentry(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    init_git_repo(repo_root)

    queued = (PlannedSlice(slice_id="slice-01", blocked_by=(), classification=SliceClassification.PENDING),)
    paused_run = create_run_checkpoint(repo_root, "run-paused", "cw-loop/run-paused", "echo 1", queued)
    save_run_status(repo_root, paused_run.run_id, RunStatus.PAUSED)

    active_run = create_run_checkpoint(repo_root, "run-active", "cw-loop/run-active", "echo 2", queued)

    with acquire_run_lock(repo_root, active_run.run_id):
        with pytest.raises(CheckpointError) as locked_err:
            with acquire_run_lock(repo_root, active_run.run_id):
                pass
        assert locked_err.value.code == "RUN_LOCKED"

        # Latest resumable lookup skips the actively locked run and selects the paused one.
        selected = load_run_checkpoint(repo_root, None)
        assert selected.run_id == paused_run.run_id

        with acquire_run_lock(repo_root, paused_run.run_id):
            with pytest.raises(CheckpointError) as all_locked_err:
                load_run_checkpoint(repo_root, None)
            assert all_locked_err.value.code == "RUN_LOCKED"

    # After lock release, the unlocked RUNNING checkpoint is resumable again.
    recovered = load_run_checkpoint(repo_root, active_run.run_id)
    assert recovered.run_id == active_run.run_id


def test_checkpoint_migrates_legacy_db_missing_build_attempts_column(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    init_git_repo(repo_root)

    common_dir = resolve_git_common_dir(repo_root)
    db_path = common_dir / "cw-loop" / "runs.sqlite3"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(db_path))
    with connection:
        connection.execute(
            """
            CREATE TABLE meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )
        connection.execute("INSERT INTO meta (key, value) VALUES ('schema_version', '1')")
        connection.execute(
            """
            CREATE TABLE runs (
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
            CREATE TABLE slice_states (
                run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
                slice_id TEXT NOT NULL,
                order_index INTEGER NOT NULL,
                blocked_by_json TEXT NOT NULL,
                status TEXT NOT NULL,
                design_attempts INTEGER NOT NULL DEFAULT 0,
                worktree_path TEXT,
                slice_branch TEXT,
                base_commit TEXT,
                merged_commit TEXT,
                design_snapshot TEXT,
                last_feedback TEXT,
                error_code TEXT,
                error_message TEXT,
                PRIMARY KEY (run_id, slice_id)
            )
            """
        )
        connection.execute(
            """
            INSERT INTO runs (run_id, repo_root, run_branch, agent_cmd, status, created_at, updated_at)
            VALUES ('legacy-run', ?, 'cw-loop/run-legacy', 'echo ok', 'paused', '2026-12-28T00:00:00+00:00', '2026-12-28T00:00:00+00:00')
            """,
            (str(repo_root.resolve()),),
        )
        connection.execute(
            """
            INSERT INTO slice_states (
                run_id, slice_id, order_index, blocked_by_json, status, design_attempts
            ) VALUES ('legacy-run', 'slice-legacy', 0, '[]', 'awaiting_design_approval', 1)
            """
        )
    connection.close()

    migrated = load_run_checkpoint(repo_root, "legacy-run")
    assert migrated.slices[0].slice_id == "slice-legacy"
    assert migrated.slices[0].build_attempts == 0
    assert migrated.slices[0].log_path is None
    assert migrated.slices[0].conflict_merged is False

    verify_conn = sqlite3.connect(str(db_path))
    try:
        columns = [row[1] for row in verify_conn.execute("PRAGMA table_info(slice_states)").fetchall()]
    finally:
        verify_conn.close()
    assert "build_attempts" in columns
    assert "log_path" in columns
    assert "conflict_merged" in columns


def test_checkpoint_readonly_queries_never_create_db_and_handle_legacy_columns(tmp_path: Path) -> None:
    repo_root = tmp_path / "clean_repo"
    repo_root.mkdir()
    init_git_repo(repo_root)

    common_dir = resolve_git_common_dir(repo_root)
    cw_loop_dir = common_dir / "cw-loop"
    assert not cw_loop_dir.exists()

    assert list_runs_readonly(repo_root) == ()
    assert load_run_state_readonly(repo_root, None) is None
    with pytest.raises(CheckpointError) as missing_err:
        load_run_state_readonly(repo_root, "missing-id")
    assert missing_err.value.code == "RUN_NOT_FOUND"
    assert not cw_loop_dir.exists()

    # Legacy DB missing build_attempts, log_path, conflict_merged must remain unaltered on readonly load.
    db_path = cw_loop_dir / "runs.sqlite3"
    cw_loop_dir.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(db_path))
    with connection:
        connection.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        connection.execute("INSERT INTO meta (key, value) VALUES ('schema_version', '1')")
        connection.execute(
            """
            CREATE TABLE runs (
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
            CREATE TABLE slice_states (
                run_id TEXT NOT NULL,
                slice_id TEXT NOT NULL,
                order_index INTEGER NOT NULL,
                blocked_by_json TEXT NOT NULL,
                status TEXT NOT NULL,
                design_attempts INTEGER NOT NULL DEFAULT 0,
                worktree_path TEXT,
                slice_branch TEXT,
                base_commit TEXT,
                merged_commit TEXT,
                design_snapshot TEXT,
                last_feedback TEXT,
                error_code TEXT,
                error_message TEXT,
                PRIMARY KEY (run_id, slice_id)
            )
            """
        )
        connection.execute(
            """
            INSERT INTO runs (run_id, repo_root, run_branch, agent_cmd, status, created_at, updated_at)
            VALUES ('legacy-ro', ?, 'cw-loop/run-legacy-ro', 'echo ok', 'paused',
                    '2026-12-28T00:00:00+00:00', '2026-12-28T00:05:00+00:00')
            """,
            (str(repo_root.resolve()),),
        )
        connection.execute(
            """
            INSERT INTO slice_states (
                run_id, slice_id, order_index, blocked_by_json, status, design_attempts
            ) VALUES ('legacy-ro', 'slice-legacy', 0, '[]', 'awaiting_design_approval', 1)
            """
        )
    connection.close()

    loaded = load_run_state_readonly(repo_root, "legacy-ro")
    assert loaded is not None
    assert loaded.created_at == "2026-12-28T00:00:00+00:00"
    assert loaded.updated_at == "2026-12-28T00:05:00+00:00"
    assert loaded.slices[0].build_attempts == 0
    assert loaded.slices[0].conflict_merged is False
    assert loaded.slices[0].log_path == str(resolve_slice_log_path(repo_root, "legacy-ro", "slice-legacy"))

    verify_conn = sqlite3.connect(str(db_path))
    try:
        columns = [row[1] for row in verify_conn.execute("PRAGMA table_info(slice_states)").fetchall()]
    finally:
        verify_conn.close()
    assert "conflict_merged" not in columns
    assert "build_attempts" not in columns


def test_checkpoint_readonly_wal_concurrent_read_and_readonly_dir_fallback(tmp_path: Path) -> None:
    import os

    repo_root = tmp_path / "wal_repo"
    repo_root.mkdir()
    init_git_repo(repo_root)

    queued = (PlannedSlice(slice_id="slice-a", blocked_by=(), classification=SliceClassification.PENDING),)
    created = create_run_checkpoint(repo_root, "wal-run", "cw-loop/run-wal", "echo ok", queued)

    with acquire_run_lock(repo_root, created.run_id):
        assert is_run_currently_locked(repo_root, created.run_id) is True
        snapshot = load_run_state_readonly(repo_root, created.run_id)
        assert snapshot is not None
        assert snapshot.run_id == "wal-run"
        # Foreground writes succeed while readonly connection is queried.
        save_run_status(repo_root, created.run_id, RunStatus.PAUSED)
        snapshot2 = load_run_state_readonly(repo_root, created.run_id)
        assert snapshot2 is not None
        assert snapshot2.status == RunStatus.PAUSED

    assert is_run_currently_locked(repo_root, created.run_id) is False
    assert is_run_currently_locked(repo_root, "nonexistent-lock") is False

    # Simulate unwritable directory with WAL database: fallback to immutable=1 still reads snapshot.
    common_dir = resolve_git_common_dir(repo_root)
    cw_loop_dir = common_dir / "cw-loop"
    db_path = cw_loop_dir / "runs.sqlite3"
    # Remove any existing shm/wal sidecars after clean close, then make directory read-only.
    for sidecar_suffix in ("-shm", "-wal"):
        sidecar = Path(f"{db_path}{sidecar_suffix}")
        if sidecar.exists():
            sidecar.unlink()
    original_mode = cw_loop_dir.stat().st_mode
    try:
        os.chmod(cw_loop_dir, 0o555)
        ro_runs = list_runs_readonly(repo_root)
        assert len(ro_runs) == 1
        assert ro_runs[0].run_id == "wal-run"
    finally:
        os.chmod(cw_loop_dir, original_mode)
