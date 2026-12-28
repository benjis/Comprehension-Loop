from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

from cw_loop.checkpoint import acquire_run_lock, resolve_checkpoint_db_path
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


def write_cli_stub_agent(script_path: Path, fail_design: bool = False, log_path: Path | None = None) -> str:
    if fail_design:
        script_body = "import sys; sys.exit(0)\n"
    else:
        log_block = ""
        if log_path is not None:
            log_block = (
                f"with open({str(log_path)!r}, 'a', encoding='utf-8') as f:\n"
                "    f.write(f'{phase}:{slice_id}\\n')\n"
            )
        script_body = f"""
import json, os
from pathlib import Path

phase = os.environ["CW_LOOP_PHASE"]
slice_id = os.environ["CW_LOOP_SLICE_ID"]
worktree = Path(os.environ["CW_LOOP_WORKTREE"])
slice_dir = worktree / ".cw" / "slices" / slice_id
slice_dir.mkdir(parents=True, exist_ok=True)
{log_block}
if phase == "design":
    feedback = os.environ.get("CW_LOOP_FEEDBACK", "")
    extra = f"\\nRevised: {{feedback}}\\n" if feedback != "" else ""
    (slice_dir / "design.md").write_text(f"# Design {{slice_id}}\\n{{extra}}", encoding="utf-8")
elif phase == "build":
    (slice_dir / "build-design.md").write_text(f"# Build {{slice_id}}\\n", encoding="utf-8")
    (slice_dir / "trace.json").write_text(json.dumps({{"schemaVersion": 1, "slice": slice_id}}), encoding="utf-8")
    (worktree / f"{{slice_id}}.txt").write_text("ok\\n", encoding="utf-8")
    state_path = worktree / ".cw" / "state.json"
    if state_path.exists():
        state = json.loads(state_path.read_text(encoding="utf-8"))
    else:
        state = {{"schema_version": 1, "slices": {{}}}}
    state.setdefault("slices", {{}})[slice_id] = {{"status": "completed"}}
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
        stdin_text="s nonexistent\ns loop-02\ny\na\n",
    )

    assert result.returncode == 0
    assert_english_only(result.stdout)
    assert_english_only(result.stderr)
    assert "Added loop-02 to the skip list." in result.stdout
    assert "Scope confirmed: 1 slice(s) queued for execution." in result.stdout
    assert "--- Design Interrupt: loop-01 ---" in result.stdout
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

    # --yes skips scope confirmation, NOT the design Interrupt.
    yes_result = run_cli(
        ["run", "--repo", str(repo_root), "--yes"],
        stdin_text="a\n",
        extra_env={"CW_LOOP_AGENT_CMD": agent_cmd},
    )
    assert yes_result.returncode == 0
    assert "Scope confirmed: 1 slice(s) queued for execution." in yes_result.stdout
    assert "--- Design Interrupt: loop-02 ---" in yes_result.stdout
    assert "Run completed: 1/1 slice(s) merged into cw-loop/run-" in yes_result.stdout
    assert_english_only(yes_result.stdout)


def test_cli_run_quit_edit_and_resume_in_new_process(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    init_git_repo(repo_root)
    write_slice(repo_root, "loop-01")
    write_slice(repo_root, "loop-02", blocked_by="loop-01")
    commit_all(repo_root)

    log_path = tmp_path / "calls.log"
    agent_cmd = write_cli_stub_agent(tmp_path / "stub.py", log_path=log_path)

    # Process 1: approve loop-01, then quit at loop-02 design Interrupt.
    first_result = run_cli(
        ["run", "--repo", str(repo_root), "--yes", "--agent-cmd", agent_cmd],
        stdin_text="a\nq\n",
    )
    assert first_result.returncode == 0
    assert "Run paused (" in first_result.stdout
    assert "cw-loop resume --repo" in first_result.stdout
    assert_english_only(first_result.stdout)

    design_file_matches = re.findall(r"Design file:\s*(.+)", first_result.stdout)
    assert len(design_file_matches) == 2
    paused_design_file = Path(design_file_matches[1].strip())
    assert paused_design_file.is_file()
    paused_design_file.write_text("# Human Edited Loop 02 Design\n", encoding="utf-8")

    # Dirty the main repo to confirm resume does not require a clean main worktree.
    (repo_root / "untracked_main_note.txt").write_text("wip\n", encoding="utf-8")

    # Process 2: resume without run_id and without --agent-cmd.
    second_result = run_cli(
        ["resume", "--repo", str(repo_root)],
        stdin_text="a\n",
    )
    assert second_result.returncode == 0
    assert "Resuming Run " in second_result.stdout
    assert "Human Edited Loop 02 Design" in second_result.stdout
    assert "Run completed: 2/2 slice(s) merged into cw-loop/run-" in second_result.stdout
    assert_english_only(second_result.stdout)

    # Confirm loop-01 was not re-run and loop-02 design was not re-run.
    call_lines = log_path.read_text(encoding="utf-8").splitlines()
    assert call_lines == ["design:loop-01", "build:loop-01", "design:loop-02", "build:loop-02"]


def test_cli_design_interrupt_eof_pauses_and_abort_exits_2(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    init_git_repo(repo_root)
    write_slice(repo_root, "loop-01")
    commit_all(repo_root)
    agent_cmd = write_cli_stub_agent(tmp_path / "stub.py")

    # Empty stdin on --yes triggers EOF at design Interrupt -> clean pause (exit 0).
    eof_result = run_cli(["run", "--repo", str(repo_root), "--yes", "--agent-cmd", agent_cmd], stdin_text="")
    assert eof_result.returncode == 0
    assert "Run paused (" in eof_result.stdout
    assert_english_only(eof_result.stdout)

    # Resume, try blank revise (should re-prompt), then revise with feedback, then abort (exit 2).
    abort_result = run_cli(
        ["resume", "--repo", str(repo_root)],
        stdin_text="r   \nr add error table\nx\n",
    )
    assert abort_result.returncode == 2
    assert "Revised: add error table" in abort_result.stdout
    assert "Run aborted" in abort_result.stdout
    assert_english_only(abort_result.stdout)


def test_cli_resume_error_paths_and_initial_design_failure(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    init_git_repo(repo_root)
    write_slice(repo_root, "loop-01")
    commit_all(repo_root)

    no_run_result = run_cli(["resume", "--repo", str(repo_root)])
    assert no_run_result.returncode == 1
    assert "Error [NO_RESUMABLE_RUN]" in no_run_result.stderr
    assert_english_only(no_run_result.stderr)

    not_found_result = run_cli(["resume", "--repo", str(repo_root), "does-not-exist"])
    assert not_found_result.returncode == 1
    assert "Error [RUN_NOT_FOUND]" in not_found_result.stderr

    missing_agent_result = run_cli(["run", "--repo", str(repo_root), "--yes"])
    assert missing_agent_result.returncode == 1
    assert "Error [MISSING_AGENT_CMD]" in missing_agent_result.stderr

    # Initial design artifact failure stays at Interrupt; user can pause via quit.
    broken_cmd = write_cli_stub_agent(tmp_path / "broken.py", fail_design=True)
    paused_broken = run_cli(
        ["run", "--repo", str(repo_root), "--yes", "--agent-cmd", broken_cmd],
        stdin_text="q\n",
    )
    assert paused_broken.returncode == 0
    assert "INVALID_DESIGN_ARTIFACTS" in paused_broken.stdout
    assert "Run paused (" in paused_broken.stdout

    run_id_match = re.search(r"Run paused \(([^)]+)\)", paused_broken.stdout)
    assert run_id_match is not None
    paused_run_id = run_id_match.group(1)

    # Holding the Run lock in this process causes CLI resume to fail with RUN_LOCKED.
    with acquire_run_lock(repo_root, paused_run_id):
        locked_result = run_cli(["resume", "--repo", str(repo_root), paused_run_id])
        assert locked_result.returncode == 1
        assert "Error [RUN_LOCKED]" in locked_result.stderr

    # Deleting the Run Branch causes CLI resume to fail with RUN_BRANCH_MISSING.
    subprocess.run(
        ["git", "-C", str(repo_root), "branch", "-D", f"cw-loop/run-{paused_run_id}"],
        check=True,
        capture_output=True,
    )
    missing_branch_result = run_cli(["resume", "--repo", str(repo_root), paused_run_id])
    assert missing_branch_result.returncode == 1
    assert "Error [RUN_BRANCH_MISSING]" in missing_branch_result.stderr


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


def test_cli_build_retry_defer_eof_and_resume_unblock(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    init_git_repo(repo_root)
    write_slice(repo_root, "slice-a")
    write_slice(repo_root, "slice-b", blocked_by="slice-a")
    write_slice(repo_root, "slice-c")
    commit_all(repo_root)

    flag_file = tmp_path / "allow_a.txt"
    flag_file.write_text("fail", encoding="utf-8")
    agent_script = tmp_path / "cli_flaky.py"
    agent_script.write_text(
        f"""
import json, os, sys
from pathlib import Path

phase = os.environ["CW_LOOP_PHASE"]
slice_id = os.environ["CW_LOOP_SLICE_ID"]
worktree = Path(os.environ["CW_LOOP_WORKTREE"])
slice_dir = worktree / ".cw" / "slices" / slice_id
slice_dir.mkdir(parents=True, exist_ok=True)
allow_a = Path({str(flag_file)!r}).read_text(encoding="utf-8").strip()

if phase == "design":
    (slice_dir / "design.md").write_text(f"# Design {{slice_id}}\\n", encoding="utf-8")
elif phase == "build":
    if slice_id == "slice-a" and allow_a != "ok":
        sys.stdout.write("pytest failed: test_login\\n")
        sys.exit(1)
    (slice_dir / "build-design.md").write_text(f"# Build {{slice_id}}\\n", encoding="utf-8")
    (slice_dir / "trace.json").write_text(json.dumps({{"schemaVersion": 1, "slice": slice_id}}), encoding="utf-8")
    (worktree / f"{{slice_id.replace('-', '_')}}.txt").write_text("ok\\n", encoding="utf-8")
    state_path = worktree / ".cw" / "state.json"
    if state_path.exists():
        state = json.loads(state_path.read_text(encoding="utf-8"))
    else:
        state = {{"schema_version": 1, "slices": {{}}}}
    state.setdefault("slices", {{}})[slice_id] = {{"status": "completed"}}
    state_path.write_text(json.dumps(state), encoding="utf-8")
""",
        encoding="utf-8",
    )
    agent_cmd = f"{sys.executable} {agent_script}"

    # Run 1: parallel design batch designs slice-a and slice-c -> approve both -> slice-a fails twice -> invalid input -> defer (d) -> slice-c builds & merges -> paused.
    first_result = run_cli(
        ["run", "--repo", str(repo_root), "--yes", "--agent-cmd", agent_cmd],
        stdin_text="a\na\nbad\nd\n",
    )
    assert first_result.returncode == 0
    assert "retrying once with failure summary" in first_result.stdout
    assert "--- Build Failure Interrupt: slice-a ---" in first_result.stdout
    assert "Attempts: 2" in first_result.stdout
    assert "Blocked downstream slices: slice-b" in first_result.stdout
    assert "Invalid input." in first_result.stdout
    assert "1/3 completed, 1 failed (slice-a), 1 blocked (slice-b)." in first_result.stdout
    assert_english_only(first_result.stdout)

    # Resume 1 with EOF at Build Failure Interrupt -> clean pause (exit 0).
    eof_result = run_cli(["resume", "--repo", str(repo_root)], stdin_text="")
    assert eof_result.returncode == 0
    assert "--- Build Failure Interrupt: slice-a ---" in eof_result.stdout
    assert "Run paused (" in eof_result.stdout
    assert_english_only(eof_result.stdout)

    # Resume 2: fix slice-a -> retry (t) -> slice-b unblocks -> approve -> completed 3/3.
    flag_file.write_text("ok", encoding="utf-8")
    final_result = run_cli(["resume", "--repo", str(repo_root)], stdin_text="t\na\n")
    assert final_result.returncode == 0
    assert "Run completed: 3/3 slice(s) merged into cw-loop/run-" in final_result.stdout
    assert_english_only(final_result.stdout)


def test_cli_build_interrupt_abort_exits_2(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    init_git_repo(repo_root)
    write_slice(repo_root, "slice-a")
    commit_all(repo_root)

    agent_script = tmp_path / "cli_abort.py"
    agent_script.write_text(
        """
import os, sys
from pathlib import Path
phase = os.environ["CW_LOOP_PHASE"]
slice_id = os.environ["CW_LOOP_SLICE_ID"]
worktree = Path(os.environ["CW_LOOP_WORKTREE"])
slice_dir = worktree / ".cw" / "slices" / slice_id
slice_dir.mkdir(parents=True, exist_ok=True)
if phase == "design":
    (slice_dir / "design.md").write_text("# Design\\n", encoding="utf-8")
else:
    sys.stderr.write("broken build")
    sys.exit(3)
""",
        encoding="utf-8",
    )
    agent_cmd = f"{sys.executable} {agent_script}"

    abort_result = run_cli(
        ["run", "--repo", str(repo_root), "--yes", "--agent-cmd", agent_cmd],
        stdin_text="a\nx\n",
    )
    assert abort_result.returncode == 2
    assert "--- Build Failure Interrupt: slice-a ---" in abort_result.stdout
    assert "Run aborted on cw-loop/run-" in abort_result.stdout
    assert_english_only(abort_result.stdout)


def test_cli_parallel_dispatch_log_isolation_and_overlap_notice(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    init_git_repo(repo_root)
    write_slice(repo_root, "slice-a")
    write_slice(repo_root, "slice-b")
    commit_all(repo_root)

    agent_script = tmp_path / "cli_parallel.py"
    agent_script.write_text(
        """
import json, os, sys
from pathlib import Path
phase = os.environ["CW_LOOP_PHASE"]
slice_id = os.environ["CW_LOOP_SLICE_ID"]
worktree = Path(os.environ["CW_LOOP_WORKTREE"])
slice_dir = worktree / ".cw" / "slices" / slice_id
slice_dir.mkdir(parents=True, exist_ok=True)
sys.stdout.write(f"NOISY_AGENT_OUTPUT_{slice_id}\\n")
if phase == "design":
    (slice_dir / "design.md").write_text(
        f"# Design {slice_id}\\n\\n### Blast Radius\\n- `src/shared.py` — edits shared\\n",
        encoding="utf-8",
    )
elif phase == "build":
    (slice_dir / "build-design.md").write_text(f"# Build {slice_id}\\n", encoding="utf-8")
    (slice_dir / "trace.json").write_text(json.dumps({"schemaVersion": 1, "slice": slice_id}), encoding="utf-8")
    (worktree / f"{slice_id.replace('-', '_')}.py").write_text("OK = 1\\n", encoding="utf-8")
    state_path = worktree / ".cw" / "state.json"
    state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {"slices": {}}
    state.setdefault("slices", {})[slice_id] = {"status": "completed"}
    state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")
""",
        encoding="utf-8",
    )
    agent_cmd = f"{sys.executable} {agent_script}"

    result = run_cli(
        ["run", "--repo", str(repo_root), "--yes", "--agent-cmd", agent_cmd],
        stdin_text="a\na\n",
    )
    assert result.returncode == 0
    assert_english_only(result.stdout)
    assert "Dispatching parallel design batch (2 slices): slice-a, slice-b" in result.stdout
    assert "Blast Radius overlap detected: slice-a <-> slice-b (src/shared.py)" in result.stdout
    assert "NOISY_AGENT_OUTPUT_" not in result.stdout
    log_matches = re.findall(r"Log file:\s*(.+)", result.stdout)
    assert len(log_matches) == 2
    for raw_log_path in log_matches:
        log_file = Path(raw_log_path.strip())
        assert log_file.is_file()
        assert "NOISY_AGENT_OUTPUT_" in log_file.read_text(encoding="utf-8")


def test_cli_auto_merge_conflict_resolution_and_failure_escalation(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    init_git_repo(repo_root)
    (repo_root / "shared.py").write_text("VALUE = 0\n", encoding="utf-8")
    (repo_root / ".cw").mkdir(parents=True, exist_ok=True)
    (repo_root / ".cw" / "state.json").write_text(json.dumps({"schema_version": 1, "slices": {}}, indent=2) + "\n", encoding="utf-8")
    write_slice(repo_root, "slice-a")
    write_slice(repo_root, "slice-b")
    commit_all(repo_root)

    agent_script = tmp_path / "cli_conflict.py"
    agent_script.write_text(
        """
import json, os, sys
from pathlib import Path
phase = os.environ["CW_LOOP_PHASE"]
slice_id = os.environ["CW_LOOP_SLICE_ID"]
worktree = Path(os.environ["CW_LOOP_WORKTREE"])
slice_dir = worktree / ".cw" / "slices" / slice_id
slice_dir.mkdir(parents=True, exist_ok=True)
sys.stdout.write(f"RAW_CONFLICT_NOISE_{phase}_{slice_id}\\n")
if phase == "design":
    declared = "a.py" if slice_id == "slice-a" else "b.py"
    (slice_dir / "design.md").write_text(f"# Design {slice_id}\\n\\n### Blast Radius\\n- `{declared}`\\n", encoding="utf-8")
elif phase == "build":
    (slice_dir / "build-design.md").write_text(f"# Build {slice_id}\\n", encoding="utf-8")
    (slice_dir / "trace.json").write_text(json.dumps({"schemaVersion": 1, "slice": slice_id}), encoding="utf-8")
    val = "1" if slice_id == "slice-a" else "2"
    (worktree / "shared.py").write_text(f"VALUE = {val}\\n", encoding="utf-8")
    state_path = worktree / ".cw" / "state.json"
    state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {"schema_version": 1, "slices": {}}
    state.setdefault("slices", {})[slice_id] = {
        "status": "completed",
        "build": {"test_commands": [f"{sys.executable} -c \\"import sys; sys.exit(0)\\""]},
    }
    state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")
elif phase == "merge_conflict":
    (worktree / "shared.py").write_text("VALUE = 3\\n", encoding="utf-8")
""",
        encoding="utf-8",
    )
    agent_cmd = f"{sys.executable} {agent_script}"

    ok_result = run_cli(
        ["run", "--repo", str(repo_root), "--yes", "--agent-cmd", agent_cmd],
        stdin_text="a\na\n",
    )
    assert ok_result.returncode == 0
    assert_english_only(ok_result.stdout)
    assert "merge conflict detected (shared.py) -> resolving with agent..." in ok_result.stdout
    assert "conflict resolved & re-verified -> merged into " in ok_result.stdout
    assert "RAW_CONFLICT_NOISE_" not in ok_result.stdout

    ok_conn = sqlite3.connect(str(resolve_checkpoint_db_path(repo_root)))
    try:
        ok_flags = sorted(
            int(flag)
            for (flag,) in ok_conn.execute("SELECT conflict_merged FROM slice_states").fetchall()
        )
    finally:
        ok_conn.close()
    assert ok_flags == [0, 1]

    # Failure escalation path: missing build.test_commands -> fail-closed rollback + Build Failure Interrupt -> quit.
    fail_repo = tmp_path / "fail_repo"
    fail_repo.mkdir()
    init_git_repo(fail_repo)
    (fail_repo / "shared.py").write_text("VALUE = 0\n", encoding="utf-8")
    (fail_repo / ".cw").mkdir(parents=True, exist_ok=True)
    (fail_repo / ".cw" / "state.json").write_text(json.dumps({"schema_version": 1, "slices": {}}, indent=2) + "\n", encoding="utf-8")
    write_slice(fail_repo, "slice-a")
    write_slice(fail_repo, "slice-b")
    commit_all(fail_repo)

    no_tests_script = tmp_path / "cli_no_tests.py"
    no_tests_script.write_text(
        """
import json, os
from pathlib import Path
phase = os.environ["CW_LOOP_PHASE"]
slice_id = os.environ["CW_LOOP_SLICE_ID"]
worktree = Path(os.environ["CW_LOOP_WORKTREE"])
slice_dir = worktree / ".cw" / "slices" / slice_id
slice_dir.mkdir(parents=True, exist_ok=True)
if phase == "design":
    declared = "a.py" if slice_id == "slice-a" else "b.py"
    (slice_dir / "design.md").write_text(f"# Design {slice_id}\\n\\n### Blast Radius\\n- `{declared}`\\n", encoding="utf-8")
elif phase == "build":
    (slice_dir / "build-design.md").write_text(f"# Build {slice_id}\\n", encoding="utf-8")
    (slice_dir / "trace.json").write_text(json.dumps({"schemaVersion": 1, "slice": slice_id}), encoding="utf-8")
    val = "1" if slice_id == "slice-a" else "2"
    (worktree / "shared.py").write_text(f"VALUE = {val}\\n", encoding="utf-8")
    state_path = worktree / ".cw" / "state.json"
    state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {"schema_version": 1, "slices": {}}
    state.setdefault("slices", {})[slice_id] = {"status": "completed"}
    state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")
elif phase == "merge_conflict":
    (worktree / "shared.py").write_text("VALUE = 3\\n", encoding="utf-8")
""",
        encoding="utf-8",
    )
    fail_result = run_cli(
        ["run", "--repo", str(fail_repo), "--yes", "--agent-cmd", f"{sys.executable} {no_tests_script}"],
        stdin_text="a\na\nq\n",
    )
    assert fail_result.returncode == 0
    assert_english_only(fail_result.stdout)
    assert "rolled back merge" in fail_result.stdout
    assert "Build Failure Interrupt:" in fail_result.stdout
    assert "MERGE_REVERIFY_FAILED" in fail_result.stdout

    fail_conn = sqlite3.connect(str(resolve_checkpoint_db_path(fail_repo)))
    try:
        fail_flags = [
            int(flag)
            for (flag,) in fail_conn.execute("SELECT conflict_merged FROM slice_states").fetchall()
        ]
    finally:
        fail_conn.close()
    assert fail_flags == [0, 0]


def test_cli_status_empty_repo_errors_and_conflict_flags(tmp_path: Path) -> None:
    repo_root = tmp_path / "empty_repo"
    repo_root.mkdir()
    init_git_repo(repo_root)
    write_slice(repo_root, "slice-a")
    commit_all(repo_root)

    status_empty = run_cli(["status", "--repo", str(repo_root)])
    assert status_empty.returncode == 0
    assert "No recorded runs found for this repository." in status_empty.stdout
    assert_english_only(status_empty.stdout)
    assert not (repo_root / ".git" / "cw-loop").exists()

    all_empty = run_cli(["status", "--all", "--repo", str(repo_root)])
    assert all_empty.returncode == 0
    assert "No recorded runs found for this repository." in all_empty.stdout
    assert not (repo_root / ".git" / "cw-loop").exists()

    missing_id = run_cli(["status", "missing-run", "--repo", str(repo_root)])
    assert missing_id.returncode == 1
    assert "Error [RUN_NOT_FOUND]" in missing_id.stderr

    conflict_flags = run_cli(["status", "--all", "some-run", "--repo", str(repo_root)])
    assert conflict_flags.returncode == 2
    assert "cannot be used together" in conflict_flags.stderr

    not_git = tmp_path / "not_a_repo"
    not_git.mkdir()
    non_git_result = run_cli(["status", "--repo", str(not_git)])
    assert non_git_result.returncode == 1
    assert "Error [NOT_A_GIT_REPO]" in non_git_result.stderr


def test_cli_status_concurrent_active_run_and_history_list(tmp_path: Path) -> None:
    import time

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    init_git_repo(repo_root)
    write_slice(repo_root, "slice-a")
    write_slice(repo_root, "slice-b", blocked_by="slice-a")
    commit_all(repo_root)
    agent_cmd = write_cli_stub_agent(tmp_path / "stub.py")

    environment = os.environ.copy()
    existing_pythonpath = environment.get("PYTHONPATH", "")
    environment["PYTHONPATH"] = f"{SRC_DIR}{os.pathsep}{existing_pythonpath}" if existing_pythonpath != "" else str(SRC_DIR)

    foreground = subprocess.Popen(
        [sys.executable, "-m", "cw_loop.cli", "run", "--repo", str(repo_root), "--yes", "--agent-cmd", agent_cmd],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=environment,
    )
    try:
        # Wait until foreground hits the Design Interrupt and writes awaiting_design_approval.
        db_path = resolve_checkpoint_db_path(repo_root)
        reached_interrupt = False
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            if db_path.is_file():
                try:
                    conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
                    row = conn.execute(
                        "SELECT status FROM slice_states WHERE slice_id = 'slice-a'"
                    ).fetchone()
                    conn.close()
                    if row is not None and row[0] == "awaiting_design_approval":
                        reached_interrupt = True
                        break
                except sqlite3.Error:
                    pass
            time.sleep(0.05)
        assert reached_interrupt is True

        # Query status concurrently while foreground process holds the Run lock.
        status_active = run_cli(["status", "--repo", str(repo_root)])
        assert status_active.returncode == 0
        assert_english_only(status_active.stdout)
        assert "(active)" in status_active.stdout
        assert "Resume:" not in status_active.stdout
        assert "awaiting_design_approval" in status_active.stdout
        assert "Pending Interrupts:" in status_active.stdout
        assert "slice-a [design approval]" in status_active.stdout
        assert ".log" in status_active.stdout

        status_all = run_cli(["status", "--all", "--repo", str(repo_root)])
        assert status_all.returncode == 0
        assert_english_only(status_all.stdout)
        assert "Recorded Runs" in status_all.stdout
        assert "(active)" in status_all.stdout
        assert "1 pending" in status_all.stdout

        # Now approve both slices so foreground finishes cleanly.
        assert foreground.stdin is not None
        foreground.stdin.write("a\na\n")
        foreground.stdin.flush()
        stdout_text, stderr_text = foreground.communicate(timeout=30)
    finally:
        if foreground.poll() is None:
            foreground.kill()
            foreground.wait(timeout=5)

    assert foreground.returncode == 0, stderr_text
    assert "Run completed: 2/2 slice(s) merged into cw-loop/run-" in stdout_text
    assert "=== Run Summary ===" in stdout_text
    assert "No high-risk signals detected (no hotspots, auto conflict merges, or design drift)." in stdout_text


def test_cli_run_summary_highlights_hotspot_conflict_drift_and_aborted_run(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    init_git_repo(repo_root)
    (repo_root / "shared.py").write_text("VALUE = 0\n", encoding="utf-8")
    (repo_root / ".cw").mkdir(parents=True, exist_ok=True)
    (repo_root / ".cw" / "state.json").write_text(
        json.dumps({"schema_version": 1, "slices": {}}, indent=2) + "\n",
        encoding="utf-8",
    )
    write_slice(repo_root, "slice-a")
    write_slice(repo_root, "slice-b")
    commit_all(repo_root)
    main_head_before = subprocess.check_output(
        ["git", "-C", str(repo_root), "rev-parse", "main"],
        text=True,
    ).strip()

    agent_script = tmp_path / "summary_agent.py"
    agent_script.write_text(
        f"""
import json, os, sys
from pathlib import Path
phase = os.environ["CW_LOOP_PHASE"]
slice_id = os.environ["CW_LOOP_SLICE_ID"]
worktree = Path(os.environ["CW_LOOP_WORKTREE"])
slice_dir = worktree / ".cw" / "slices" / slice_id
slice_dir.mkdir(parents=True, exist_ok=True)
if phase == "design":
    declared = "a.py" if slice_id == "slice-a" else "b.py"
    (slice_dir / "design.md").write_text(f"# Design {{slice_id}}\\n\\n### Blast Radius\\n- `{{declared}}`\\n", encoding="utf-8")
elif phase == "build":
    if slice_id == "slice-a":
        trace = {{
            "schemaVersion": 1,
            "slice": slice_id,
            "nodes": [
                {{"id": "R1", "type": "requirement", "kind": "business", "summary": "r1"}},
                {{"id": "R2", "type": "requirement", "kind": "business", "summary": "r2"}},
                {{"id": "D1", "type": "design", "kind": "rule", "origin": "design", "summary": "d1"}},
                {{"id": "D2", "type": "design", "kind": "rule", "origin": "design", "summary": "d2"}},
                {{"id": "C1", "type": "code", "kind": "symbol", "anchor": "src/app/core.py#dispatch"}},
            ],
            "edges": [
                {{"from": "R1", "to": "D1", "relation": "realized_by"}},
                {{"from": "R2", "to": "D1", "relation": "realized_by"}},
                {{"from": "D1", "to": "C1", "relation": "implemented_by"}},
                {{"from": "D2", "to": "C1", "relation": "implemented_by"}},
            ],
        }}
        build_doc = "# Build A\\n\\n## Structural Delta\\n\\nNone\\n"
    else:
        trace = {{
            "schemaVersion": 1,
            "slice": slice_id,
            "nodes": [
                {{"id": "BD1", "type": "design", "kind": "rule", "origin": "build-delta", "summary": "runtime tweak"}},
            ],
            "edges": [],
        }}
        build_doc = "# Build B\\n\\n## Structural Delta\\n\\n| Loc | Delta |\\n| --- | --- |\\n| `shared.py` | merged |\\n"
    (slice_dir / "build-design.md").write_text(build_doc, encoding="utf-8")
    (slice_dir / "trace.json").write_text(json.dumps(trace), encoding="utf-8")
    val = "1" if slice_id == "slice-a" else "2"
    (worktree / "shared.py").write_text(f"VALUE = {{val}}\\n", encoding="utf-8")
    state_path = worktree / ".cw" / "state.json"
    state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {{"schema_version": 1, "slices": {{}}}}
    state.setdefault("slices", {{}})[slice_id] = {{
        "status": "completed",
        "build": {{"test_commands": ["{sys.executable} -c \\"import sys; sys.exit(0)\\""]}},
    }}
    state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")
elif phase == "merge_conflict":
    (worktree / "shared.py").write_text("VALUE = 3\\n", encoding="utf-8")
""",
        encoding="utf-8",
    )

    result = run_cli(
        ["run", "--repo", str(repo_root), "--yes", "--agent-cmd", f"{sys.executable} {agent_script}"],
        stdin_text="a\na\n",
    )
    assert result.returncode == 0
    assert_english_only(result.stdout)
    assert "=== Run Summary ===" in result.stdout
    assert "slice-a" in result.stdout
    assert "slice-b" in result.stdout
    assert "hotspot" in result.stdout
    assert "conflict-merged" in result.stdout
    assert "design-drift" in result.stdout
    assert (
        "slice-b [conflict-merged, design-drift]" in result.stdout
        or "slice-a [hotspot, conflict-merged]" in result.stdout
    )
    assert "src/app/core.py#dispatch (2 designs / 2 reqs)" in result.stdout
    assert "BD1" in result.stdout
    assert "/cw-walkthrough --slice slice-b" in result.stdout
    assert "/cw-walkthrough --slice slice-a" in result.stdout
    assert "main branch untouched; not auto-merged" in result.stdout

    # Confirm main branch was untouched.
    main_head_after = subprocess.check_output(
        ["git", "-C", str(repo_root), "rev-parse", "main"],
        text=True,
    ).strip()
    assert main_head_after == main_head_before

    # Replay summary via cw-loop status <run_id>.
    conn = sqlite3.connect(str(resolve_checkpoint_db_path(repo_root)))
    run_id = conn.execute("SELECT run_id FROM runs").fetchone()[0]
    conn.close()
    replay = run_cli(["status", run_id, "--repo", str(repo_root)])
    assert replay.returncode == 0
    assert_english_only(replay.stdout)
    assert "=== Run Summary ===" in replay.stdout
    assert "conflict-merged" in replay.stdout
    assert "design-drift" in replay.stdout
    assert "hotspot" in replay.stdout
    assert "Pending Interrupts:" not in replay.stdout

    # Aborted run with partially merged slice also prints Run Summary and exits 2 with 0 pending interrupts.
    abort_repo = tmp_path / "abort_partial_repo"
    abort_repo.mkdir()
    init_git_repo(abort_repo)
    write_slice(abort_repo, "slice-a")
    write_slice(abort_repo, "slice-b", blocked_by="slice-a")
    commit_all(abort_repo)

    abort_agent = tmp_path / "abort_partial_agent.py"
    abort_agent.write_text(
        """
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
    (slice_dir / "build-design.md").write_text("## Structural Delta\\n\\n- extra helper\\n", encoding="utf-8")
    (slice_dir / "trace.json").write_text(json.dumps({"schemaVersion": 1, "slice": slice_id, "nodes": [], "edges": []}), encoding="utf-8")
    (worktree / f"{slice_id}.txt").write_text("ok\\n", encoding="utf-8")
    state_path = worktree / ".cw" / "state.json"
    state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {"schema_version": 1, "slices": {}}
    state.setdefault("slices", {})[slice_id] = {"status": "completed"}
    state_path.write_text(json.dumps(state), encoding="utf-8")
""",
        encoding="utf-8",
    )
    aborted = run_cli(
        ["run", "--repo", str(abort_repo), "--yes", "--agent-cmd", f"{sys.executable} {abort_agent}"],
        stdin_text="a\nx\n",
    )
    assert aborted.returncode == 2
    assert "Run aborted on cw-loop/run-" in aborted.stdout
    assert "=== Run Summary ===" in aborted.stdout
    assert "design-drift" in aborted.stdout
    assert_english_only(aborted.stdout)

    abort_conn = sqlite3.connect(str(resolve_checkpoint_db_path(abort_repo)))
    abort_run_id = abort_conn.execute("SELECT run_id FROM runs").fetchone()[0]
    abort_conn.close()
    abort_all = run_cli(["status", "--all", "--repo", str(abort_repo)])
    assert abort_all.returncode == 0
    assert "0 pending" in abort_all.stdout
    abort_status = run_cli(["status", abort_run_id, "--repo", str(abort_repo)])
    assert abort_status.returncode == 0
    assert "Pending Interrupts:" not in abort_status.stdout
    assert "=== Run Summary ===" in abort_status.stdout
