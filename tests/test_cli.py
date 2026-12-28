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


def run_cli(
    args: list[str],
    stdin_text: str = "",
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    environment = os.environ.copy()
    existing_pythonpath = environment.get("PYTHONPATH", "")
    if existing_pythonpath != "":
        environment["PYTHONPATH"] = f"{SRC_DIR}{os.pathsep}{existing_pythonpath}"
    else:
        environment["PYTHONPATH"] = str(SRC_DIR)
    environment.pop("CW_LOOP_AGENT_CMD", None)
    if extra_env is not None:
        environment.update(extra_env)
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


def write_cli_stub_agent(script_path: Path, fail_design: bool = False) -> str:
    if fail_design:
        script_body = "import sys; sys.exit(0)\n"
    else:
        script_body = """
import json, os
from pathlib import Path

phase = os.environ["CW_LOOP_PHASE"]
slice_id = os.environ["CW_LOOP_SLICE_ID"]
worktree = Path(os.environ["CW_LOOP_WORKTREE"])
slice_dir = worktree / ".cw" / "slices" / slice_id
slice_dir.mkdir(parents=True, exist_ok=True)
if phase == "design":
    (slice_dir / "design.md").write_text(f"# Design {slice_id}\\n", encoding="utf-8")
elif phase == "build":
    (slice_dir / "build-design.md").write_text(f"# Build {slice_id}\\n", encoding="utf-8")
    (slice_dir / "trace.json").write_text(json.dumps({"schemaVersion": 1, "slice": slice_id}), encoding="utf-8")
    (worktree / f"{slice_id}.txt").write_text("ok\\n", encoding="utf-8")
    state_path = worktree / ".cw" / "state.json"
    if state_path.exists():
        state = json.loads(state_path.read_text(encoding="utf-8"))
    else:
        state = {"schema_version": 1, "slices": {}}
    state.setdefault("slices", {})[slice_id] = {"status": "completed"}
    state_path.write_text(json.dumps(state), encoding="utf-8")
"""
    script_path.write_text(script_body, encoding="utf-8")
    return f"{sys.executable} {script_path}"


def test_run_command_interactive_skip_and_confirm(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    init_git_repo(repo_root)
    write_slice(repo_root, "loop-01")
    write_slice(repo_root, "loop-02", blocked_by="loop-01")
    commit_all(repo_root)
    agent_cmd = write_cli_stub_agent(tmp_path / "stub.py")

    result = run_cli(
        ["run", "--repo", str(repo_root), "--agent-cmd", agent_cmd],
        stdin_text="s nonexistent\ns loop-02\ny\n",
    )

    assert result.returncode == 0
    assert_english_only(result.stdout)
    assert_english_only(result.stderr)
    assert "Added loop-02 to the skip list." in result.stdout
    assert "Scope confirmed: 1 slice(s) queued for execution." in result.stdout
    assert "Run completed: 1/1 slice(s) merged into cw-loop/run-" in result.stdout


def test_run_command_cancel_and_eof_return_exit_2(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    init_git_repo(repo_root)
    write_slice(repo_root, "loop-01")
    commit_all(repo_root)
    agent_cmd = write_cli_stub_agent(tmp_path / "stub.py")

    cancel_result = run_cli(["run", "--repo", str(repo_root), "--agent-cmd", agent_cmd], stdin_text="n\n")
    assert cancel_result.returncode == 2
    assert "Cancelled" in cancel_result.stdout
    assert_english_only(cancel_result.stdout)

    eof_result = run_cli(["run", "--repo", str(repo_root), "--agent-cmd", agent_cmd], stdin_text="")
    assert eof_result.returncode == 2
    assert "Aborted: no confirmation received." in eof_result.stdout
    assert_english_only(eof_result.stdout)

    branches_after = subprocess.check_output(["git", "-C", str(repo_root), "branch", "--list"], text=True)
    assert "cw-loop/run-" not in branches_after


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
    agent_cmd = write_cli_stub_agent(tmp_path / "stub.py")

    yes_result = run_cli(
        ["run", "--repo", str(repo_root), "--yes"],
        extra_env={"CW_LOOP_AGENT_CMD": agent_cmd},
    )
    assert yes_result.returncode == 0
    assert "Scope confirmed: 1 slice(s) queued for execution." in yes_result.stdout
    assert "Run completed: 1/1 slice(s) merged into cw-loop/run-" in yes_result.stdout
    assert_english_only(yes_result.stdout)


def test_run_command_missing_agent_and_artifact_failure(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    init_git_repo(repo_root)
    write_slice(repo_root, "loop-01")
    commit_all(repo_root)

    missing_result = run_cli(["run", "--repo", str(repo_root), "--yes"])
    assert missing_result.returncode == 1
    assert "Error [MISSING_AGENT_CMD]" in missing_result.stderr
    assert_english_only(missing_result.stderr)
    branches_after_missing = subprocess.check_output(["git", "-C", str(repo_root), "branch", "--list"], text=True)
    assert "cw-loop/run-" not in branches_after_missing

    broken_cmd = write_cli_stub_agent(tmp_path / "broken.py", fail_design=True)
    fail_result = run_cli(["run", "--repo", str(repo_root), "--yes", "--agent-cmd", broken_cmd])
    assert fail_result.returncode == 1
    assert "Error [INVALID_DESIGN_ARTIFACTS]" in fail_result.stderr
    assert "Run aborted on cw-loop/run-" in fail_result.stdout
    assert_english_only(fail_result.stdout)
    assert_english_only(fail_result.stderr)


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
