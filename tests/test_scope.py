from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from cw_loop.scope import (
    RunScope,
    ScopeValidationError,
    SliceClassification,
    apply_user_skips,
    build_run_scope,
)


def init_git_repo(repo_root: Path) -> None:
    subprocess.run(["git", "init", "-b", "main", str(repo_root)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo_root), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo_root), "config", "user.name", "Test User"], check=True)


def commit_all(repo_root: Path, message: str = "commit") -> None:
    subprocess.run(["git", "-C", str(repo_root), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo_root), "commit", "-m", message], check=True, capture_output=True)


def write_slice(
    repo_root: Path,
    slice_id: str,
    blocked_by: str = "None (can start immediately)",
    status: str | None = "ready-for-design",
    with_build_design: bool = False,
) -> Path:
    slice_directory = repo_root / ".cw" / "slices" / slice_id
    slice_directory.mkdir(parents=True, exist_ok=True)
    lines = [
        f"# {slice_id}",
        "",
        "**Spec:** demo",
        "",
        f"**Blocked by:** {blocked_by}",
    ]
    if status is not None:
        lines.extend(["", f"**Status:** {status}"])
    lines.extend(["", "**What to build:** Example behavior."])
    (slice_directory / "slice.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    if with_build_design:
        (slice_directory / "build-design.md").write_text("# Build Design\n", encoding="utf-8")
    return slice_directory


def write_state(repo_root: Path, content: str) -> None:
    cw_directory = repo_root / ".cw"
    cw_directory.mkdir(parents=True, exist_ok=True)
    (cw_directory / "state.json").write_text(content, encoding="utf-8")


def test_build_run_scope_orders_topologically_and_normalizes_subdirectory(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    init_git_repo(repo_root)
    write_slice(repo_root, "slice-c", blocked_by="slice-a, slice-b")
    write_slice(repo_root, "slice-b", blocked_by="None")
    write_slice(repo_root, "slice-a", blocked_by="none (can start immediately)")
    subdirectory = repo_root / "nested" / "folder"
    subdirectory.mkdir(parents=True)
    (subdirectory / "keep.txt").write_text("ok\n", encoding="utf-8")
    commit_all(repo_root)

    scope = build_run_scope(subdirectory)

    assert isinstance(scope, RunScope)
    assert scope.repo_root == repo_root.resolve()
    ordered_ids = [item.slice_id for item in scope.ordered_slices]
    assert ordered_ids == ["slice-a", "slice-b", "slice-c"]
    assert scope.queued_ids() == ("slice-a", "slice-b", "slice-c")
    assert scope.warnings == ()


def test_build_run_scope_includes_non_kebab_case_directories_with_slice_md(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    init_git_repo(repo_root)
    write_slice(repo_root, "S01_Auth", blocked_by="None")
    write_slice(repo_root, "slice-02", blocked_by="S01_Auth")
    commit_all(repo_root)

    scope = build_run_scope(repo_root)

    ordered_ids = [item.slice_id for item in scope.ordered_slices]
    assert ordered_ids == ["S01_Auth", "slice-02"]


def test_build_run_scope_rejects_non_git_directory(tmp_path: Path) -> None:
    with pytest.raises(ScopeValidationError) as error_info:
        build_run_scope(tmp_path)

    assert error_info.value.code == "NOT_A_GIT_REPO"


def test_build_run_scope_rejects_dirty_business_file(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    init_git_repo(repo_root)
    write_slice(repo_root, "slice-a")
    commit_all(repo_root)
    (repo_root / "app.py").write_text("print('dirty')\n", encoding="utf-8")

    with pytest.raises(ScopeValidationError) as error_info:
        build_run_scope(repo_root)

    assert error_info.value.code == "DIRTY_WORKTREE"
    assert "app.py" in error_info.value.message


def test_build_run_scope_rejects_dirty_cw_file(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    init_git_repo(repo_root)
    write_slice(repo_root, "slice-a")
    commit_all(repo_root)
    write_slice(repo_root, "slice-b")

    with pytest.raises(ScopeValidationError) as error_info:
        build_run_scope(repo_root)

    assert error_info.value.code == "DIRTY_WORKTREE"
    assert ".cw/" in error_info.value.message


def test_build_run_scope_rejects_empty_slices(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    init_git_repo(repo_root)
    (repo_root / "README.md").write_text("empty\n", encoding="utf-8")
    commit_all(repo_root)

    with pytest.raises(ScopeValidationError) as error_info:
        build_run_scope(repo_root)

    assert error_info.value.code == "EMPTY_SLICES"


def test_build_run_scope_rejects_missing_blocked_by_field(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    init_git_repo(repo_root)
    slice_directory = repo_root / ".cw" / "slices" / "slice-a"
    slice_directory.mkdir(parents=True)
    (slice_directory / "slice.md").write_text("# slice-a\n\nNo blocked by line.\n", encoding="utf-8")
    commit_all(repo_root)

    with pytest.raises(ScopeValidationError) as error_info:
        build_run_scope(repo_root)

    assert error_info.value.code == "INVALID_SLICE_FORMAT"
    assert "slice-a" in error_info.value.message


def test_build_run_scope_rejects_missing_dependency(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    init_git_repo(repo_root)
    write_slice(repo_root, "slice-a", blocked_by="ghost-slice")
    commit_all(repo_root)

    with pytest.raises(ScopeValidationError) as error_info:
        build_run_scope(repo_root)

    assert error_info.value.code == "MISSING_DEPENDENCY"
    assert "slice-a -> ghost-slice" in error_info.value.message


def test_build_run_scope_rejects_dependency_cycle_and_self_cycle(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    init_git_repo(repo_root)
    write_slice(repo_root, "loop-a", blocked_by="loop-b")
    write_slice(repo_root, "loop-b", blocked_by="loop-a")
    commit_all(repo_root)

    with pytest.raises(ScopeValidationError) as error_info:
        build_run_scope(repo_root)

    assert error_info.value.code == "DEPENDENCY_CYCLE"
    assert "loop-a" in error_info.value.message
    assert "loop-b" in error_info.value.message


def test_build_run_scope_classifies_completed_suspected_and_user_skips(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    init_git_repo(repo_root)
    write_slice(repo_root, "s1", status="DONE")
    write_slice(repo_root, "s2", blocked_by="s1", status="ready-for-design")
    write_slice(repo_root, "s3", blocked_by="s2", status="ready-for-design", with_build_design=True)
    write_slice(repo_root, "s4", blocked_by="s3", status="ready-for-design")
    write_state(
        repo_root,
        json.dumps({"slices": {"s2": {"status": "Completed"}, "s4": {"status": None}}}),
    )
    commit_all(repo_root)

    scope = build_run_scope(repo_root, skip_ids=["s4"])

    by_id = {item.slice_id: item.classification for item in scope.ordered_slices}
    assert by_id["s1"] == SliceClassification.COMPLETED_SKIP
    assert by_id["s2"] == SliceClassification.COMPLETED_SKIP
    assert by_id["s3"] == SliceClassification.SUSPECTED_COMPLETED
    assert by_id["s4"] == SliceClassification.USER_SKIP
    assert scope.queued_ids() == ("s3",)


def test_build_run_scope_handles_invalid_state_json_and_schema(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    init_git_repo(repo_root)
    write_slice(repo_root, "s1")
    write_state(repo_root, "{not valid json")
    commit_all(repo_root)

    with pytest.raises(ScopeValidationError) as invalid_json_error:
        build_run_scope(repo_root)
    assert invalid_json_error.value.code == "INVALID_STATE_FILE"

    write_state(repo_root, json.dumps({"slices": {"s1": {"status": 123}}}))
    commit_all(repo_root, "bad status type")

    with pytest.raises(ScopeValidationError) as invalid_schema_error:
        build_run_scope(repo_root)
    assert invalid_schema_error.value.code == "INVALID_STATE_FILE"


def test_build_run_scope_warns_when_skipping_incomplete_upstream_and_apply_user_skips(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    init_git_repo(repo_root)
    write_slice(repo_root, "s1", blocked_by="None")
    write_slice(repo_root, "s2", blocked_by="s1")
    commit_all(repo_root)

    initial_scope = build_run_scope(repo_root)
    assert initial_scope.warnings == ()

    updated_scope = apply_user_skips(initial_scope, ["s1"])
    assert updated_scope.queued_ids() == ("s2",)
    assert len(updated_scope.warnings) == 1
    assert "s2" in updated_scope.warnings[0]
    assert "s1" in updated_scope.warnings[0]

    with pytest.raises(ScopeValidationError) as unknown_error:
        apply_user_skips(updated_scope, ["missing-id"])
    assert unknown_error.value.code == "UNKNOWN_SKIP_ID"
