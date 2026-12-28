from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

from cw_loop.cli import format_scope_preview
from cw_loop.scope import build_run_scope

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = PROJECT_ROOT / "src"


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
    status: str = "ready-for-design",
    with_build_design: bool = False,
) -> None:
    slice_directory = repo_root / ".cw" / "slices" / slice_id
    slice_directory.mkdir(parents=True, exist_ok=True)
    content = (
        f"# {slice_id}\n\n"
        f"**Spec:** demo\n\n"
        f"**Blocked by:** {blocked_by}\n\n"
        f"**Status:** {status}\n\n"
        "**What to build:** Example behavior.\n"
    )
    (slice_directory / "slice.md").write_text(content, encoding="utf-8")
    if with_build_design:
        (slice_directory / "build-design.md").write_text("# Build Design\n", encoding="utf-8")


def run_cli(args: list[str], stdin_text: str = "") -> subprocess.CompletedProcess[str]:
    environment = os.environ.copy()
    existing_pythonpath = environment.get("PYTHONPATH", "")
    if existing_pythonpath != "":
        environment["PYTHONPATH"] = f"{SRC_DIR}{os.pathsep}{existing_pythonpath}"
    else:
        environment["PYTHONPATH"] = str(SRC_DIR)
    return subprocess.run(
        [sys.executable, "-m", "cw_loop.cli", *args],
        input=stdin_text,
        capture_output=True,
        text=True,
        env=environment,
    )


def assert_english_only(text: str) -> None:
    assert re.search(r"[\u4e00-\u9fff]", text) is None, f"Unexpected non-English text: {text}"


def test_plan_command_outputs_english_preview_without_touching_git(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    init_git_repo(repo_root)
    write_slice(repo_root, "loop-01", status="completed")
    write_slice(repo_root, "loop-02", blocked_by="loop-01")
    write_slice(repo_root, "loop-03", blocked_by="loop-02", with_build_design=True)
    commit_all(repo_root)

    head_before = subprocess.check_output(["git", "-C", str(repo_root), "rev-parse", "HEAD"], text=True).strip()
    branches_before = subprocess.check_output(["git", "-C", str(repo_root), "branch", "--list"], text=True)
    status_before = subprocess.check_output(["git", "-C", str(repo_root), "status", "--porcelain"], text=True)

    result = run_cli(["plan", "--repo", str(repo_root), "--skip", "loop-02"])

    assert result.returncode == 0
    assert_english_only(result.stdout)
    assert_english_only(result.stderr)
    assert "[completed -> auto-skip]" in result.stdout
    assert "[user-skip]" in result.stdout
    assert "[suspected completed]" in result.stdout
    assert "Warning:" in result.stdout
    assert "loop-03 depends on manually skipped loop-02" in result.stdout

    head_after = subprocess.check_output(["git", "-C", str(repo_root), "rev-parse", "HEAD"], text=True).strip()
    branches_after = subprocess.check_output(["git", "-C", str(repo_root), "branch", "--list"], text=True)
    status_after = subprocess.check_output(["git", "-C", str(repo_root), "status", "--porcelain"], text=True)
    assert head_after == head_before
    assert branches_after == branches_before
    assert status_after == status_before


def test_plan_command_returns_exit_1_for_dirty_repo_and_cycle(tmp_path: Path) -> None:
    dirty_repo = tmp_path / "dirty"
    dirty_repo.mkdir()
    init_git_repo(dirty_repo)
    write_slice(dirty_repo, "loop-01")
    commit_all(dirty_repo)
    (dirty_repo / "src.py").write_text("x = 1\n", encoding="utf-8")

    dirty_result = run_cli(["plan", "--repo", str(dirty_repo)])
    assert dirty_result.returncode == 1
    assert "Error [DIRTY_WORKTREE]" in dirty_result.stderr
    assert_english_only(dirty_result.stderr)

    cyclic_repo = tmp_path / "cyclic"
    cyclic_repo.mkdir()
    init_git_repo(cyclic_repo)
    write_slice(cyclic_repo, "loop-a", blocked_by="loop-b")
    write_slice(cyclic_repo, "loop-b", blocked_by="loop-a")
    commit_all(cyclic_repo)

    cycle_result = run_cli(["plan", "--repo", str(cyclic_repo)])
    assert cycle_result.returncode == 1
    assert "Error [DEPENDENCY_CYCLE]" in cycle_result.stderr
    assert_english_only(cycle_result.stderr)


def test_run_command_interactive_skip_and_confirm(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    init_git_repo(repo_root)
    write_slice(repo_root, "loop-01")
    write_slice(repo_root, "loop-02", blocked_by="loop-01")
    commit_all(repo_root)

    result = run_cli(
        ["run", "--repo", str(repo_root)],
        stdin_text="s nonexistent\ns loop-02\ny\n",
    )

    assert result.returncode == 0
    assert_english_only(result.stdout)
    assert_english_only(result.stderr)
    assert "Added loop-02 to the skip list." in result.stdout
    assert "Scope confirmed: 1 slice(s) queued for execution." in result.stdout


def test_run_command_cancel_and_eof_return_exit_2(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    init_git_repo(repo_root)
    write_slice(repo_root, "loop-01")
    commit_all(repo_root)

    cancel_result = run_cli(["run", "--repo", str(repo_root)], stdin_text="n\n")
    assert cancel_result.returncode == 2
    assert "Cancelled" in cancel_result.stdout
    assert_english_only(cancel_result.stdout)

    eof_result = run_cli(["run", "--repo", str(repo_root)], stdin_text="")
    assert eof_result.returncode == 2
    assert "Aborted: no confirmation received." in eof_result.stdout
    assert_english_only(eof_result.stdout)


def test_run_command_yes_and_empty_queue_return_exit_0(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    init_git_repo(repo_root)
    write_slice(repo_root, "loop-01", status="completed")
    commit_all(repo_root)

    empty_result = run_cli(["run", "--repo", str(repo_root)])
    assert empty_result.returncode == 0
    assert "No queued slices remain." in empty_result.stdout
    assert_english_only(empty_result.stdout)

    write_slice(repo_root, "loop-02", blocked_by="loop-01")
    commit_all(repo_root, "add loop-02")

    yes_result = run_cli(["run", "--repo", str(repo_root), "--yes"])
    assert yes_result.returncode == 0
    assert "Scope confirmed: 1 slice(s) queued for execution." in yes_result.stdout
    assert_english_only(yes_result.stdout)


def test_format_scope_preview_renders_all_sections(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    init_git_repo(repo_root)
    write_slice(repo_root, "loop-01")
    commit_all(repo_root)

    scope = build_run_scope(repo_root)
    preview = format_scope_preview(scope)
    assert "Run Scope Preview" in preview
    assert "[pending]" in preview
    assert_english_only(preview)
