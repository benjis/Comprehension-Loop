from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from cw_loop.agent import (
    AgentContractError,
    AgentInvocation,
    AgentPhase,
    collect_reverification_test_commands,
    extract_design_summary,
    format_agent_failure_detail,
    resolve_agent_command,
    run_headless_agent,
    run_slice_verification_tests,
    verify_build_artifacts,
    verify_design_artifacts,
)
from cw_loop.checkpoint import (
    CheckpointError,
    RunStatus,
    SliceState,
    SliceStatus,
    create_run_checkpoint,
    load_run_checkpoint,
    save_slice_checkpoint,
)
from cw_loop.git_ops import (
    GitOperationError,
    MergeConflictContext,
    MergeOutcome,
    cleanup_slice_worktree,
    commit_and_merge_slice,
    create_run_branch,
    create_slice_worktree,
    resolve_branch_commit,
    verify_no_conflict_markers,
)
from cw_loop.runner import (
    BuildDecision,
    BuildDecisionAction,
    BuildInterruptContext,
    DesignDecision,
    DesignDecisionAction,
    DesignInterruptContext,
    resume_run,
    run_loop,
)
from cw_loop.scope import PlannedSlice, SliceClassification, build_run_scope


def init_git_repo(repo_root: Path) -> None:
    subprocess.run(["git", "init", "-b", "main", str(repo_root)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo_root), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo_root), "config", "user.name", "Test User"], check=True)


def commit_all(repo_root: Path, message: str = "commit") -> str:
    subprocess.run(["git", "-C", str(repo_root), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo_root), "commit", "-m", message], check=True, capture_output=True)
    return subprocess.check_output(["git", "-C", str(repo_root), "rev-parse", "HEAD"], text=True).strip()


def write_slice(
    repo_root: Path,
    slice_id: str,
    blocked_by: str = "None (can start immediately)",
    status: str = "ready-for-design",
) -> None:
    slice_directory = repo_root / ".cw" / "slices" / slice_id
    slice_directory.mkdir(parents=True, exist_ok=True)
    content = (
        f"# {slice_id}\n\n"
        "**Spec:** demo\n\n"
        f"**Blocked by:** {blocked_by}\n\n"
        f"**Status:** {status}\n\n"
        "**What to build:** Example slice behavior.\n"
    )
    (slice_directory / "slice.md").write_text(content, encoding="utf-8")


def write_stub_agent(script_path: Path, body: str) -> str:
    script_path.write_text(body, encoding="utf-8")
    return f"{sys.executable} {script_path}"


def read_git_ref(repo_root: Path, ref_name: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(repo_root), "rev-parse", ref_name],
        text=True,
    ).strip()


def list_tree_paths(repo_root: Path, commit_sha: str) -> set[str]:
    output = subprocess.check_output(
        ["git", "-C", str(repo_root), "ls-tree", "-r", "--name-only", commit_sha],
        text=True,
    )
    return {line.strip() for line in output.splitlines() if line.strip() != ""}


def read_git_file(repo_root: Path, commit_sha: str, relative_path: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(repo_root), "show", f"{commit_sha}:{relative_path}"],
        text=True,
    )


def approve_all(_context: DesignInterruptContext) -> DesignDecision:
    return DesignDecision(action=DesignDecisionAction.APPROVE)


def fail_on_build_interrupt(context: BuildInterruptContext) -> BuildDecision:
    raise AssertionError(f"Unexpected BuildInterruptContext for {context.slice_id}: {context.failure_summary}")


def write_valid_cw_artifacts(worktree_path: Path, slice_id: str, status_value: str = "completed") -> None:
    slice_dir = worktree_path / ".cw" / "slices" / slice_id
    slice_dir.mkdir(parents=True, exist_ok=True)
    (slice_dir / "design.md").write_text("# Design\n\nValid design.\n", encoding="utf-8")
    (slice_dir / "build-design.md").write_text("# Build Design\n\nValid build.\n", encoding="utf-8")
    (slice_dir / "trace.json").write_text(json.dumps({"schemaVersion": 1, "slice": slice_id}), encoding="utf-8")
    state_path = worktree_path / ".cw" / "state.json"
    if state_path.exists():
        state_data = json.loads(state_path.read_text(encoding="utf-8"))
    else:
        state_data = {"schema_version": 1, "slices": {}}
    state_data.setdefault("slices", {})[slice_id] = {"status": status_value}
    state_path.write_text(json.dumps(state_data, indent=2), encoding="utf-8")


def test_resolve_agent_command_cli_env_and_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CW_LOOP_AGENT_CMD", raising=False)

    with pytest.raises(AgentContractError) as missing_err:
        resolve_agent_command(None)
    assert missing_err.value.code == "MISSING_AGENT_CMD"

    monkeypatch.setenv("CW_LOOP_AGENT_CMD", "python3 stub.py {phase} {slice_id} {worktree}")
    assert resolve_agent_command(None) == "python3 stub.py {phase} {slice_id} {worktree}"
    assert resolve_agent_command("echo ok") == "echo ok"

    with pytest.raises(AgentContractError) as blank_err:
        resolve_agent_command("   ")
    assert blank_err.value.code == "INVALID_AGENT_CMD"

    with pytest.raises(AgentContractError) as quote_err:
        resolve_agent_command('python3 "unterminated')
    assert quote_err.value.code == "INVALID_AGENT_CMD"

    with pytest.raises(AgentContractError) as placeholder_err:
        resolve_agent_command("python3 stub.py {unknown}")
    assert placeholder_err.value.code == "INVALID_AGENT_CMD"


def test_run_headless_agent_passes_env_stdin_placeholders_and_handles_errors(tmp_path: Path) -> None:
    worktree_dir = tmp_path / "wt"
    worktree_dir.mkdir()
    capture_path = tmp_path / "captured.json"
    stub_script = tmp_path / "stub.py"
    command_template = write_stub_agent(
        stub_script,
        f"""
import json, os, sys
from pathlib import Path
payload = {{
    "argv": sys.argv[1:],
    "cwd": os.getcwd(),
    "stdin": sys.stdin.read(),
    "phase": os.environ.get("CW_LOOP_PHASE"),
    "slice_id": os.environ.get("CW_LOOP_SLICE_ID"),
    "worktree": os.environ.get("CW_LOOP_WORKTREE"),
    "run_branch": os.environ.get("CW_LOOP_RUN_BRANCH"),
    "repo_root": os.environ.get("CW_LOOP_REPO_ROOT"),
    "feedback": os.environ.get("CW_LOOP_FEEDBACK"),
}}
Path({str(capture_path)!r}).write_text(json.dumps(payload), encoding="utf-8")
""",
    )
    invocation = AgentInvocation(
        phase=AgentPhase.DESIGN,
        slice_id="slice-a",
        worktree_path=worktree_dir,
        run_branch="cw-loop/run-test",
        repo_root=tmp_path,
        feedback="Split API into two methods",
    )
    run_headless_agent(f"{command_template} {{phase}} {{slice_id}} {{worktree}}", invocation)

    captured = json.loads(capture_path.read_text(encoding="utf-8"))
    assert captured["argv"] == ["design", "slice-a", str(worktree_dir)]
    assert Path(captured["cwd"]).resolve() == worktree_dir.resolve()
    assert captured["phase"] == "design"
    assert captured["slice_id"] == "slice-a"
    assert captured["worktree"] == str(worktree_dir)
    assert captured["run_branch"] == "cw-loop/run-test"
    assert captured["repo_root"] == str(tmp_path)
    assert captured["feedback"] == "Split API into two methods"
    assert "Revision Feedback:" in captured["stdin"]
    assert "Split API into two methods" in captured["stdin"]

    with pytest.raises(AgentContractError) as not_found_err:
        run_headless_agent("/nonexistent/cw-loop-missing-agent-binary", invocation)
    assert not_found_err.value.code == "AGENT_EXECUTION_FAILED"

    failing_script = tmp_path / "fail.py"
    failing_cmd = write_stub_agent(failing_script, "import sys; sys.stderr.write('boom'); sys.exit(7)\n")
    with pytest.raises(AgentContractError) as fail_err:
        run_headless_agent(failing_cmd, invocation)
    assert fail_err.value.code == "AGENT_EXECUTION_FAILED"
    assert "7" in fail_err.value.message


def test_extract_design_summary_strips_details_and_truncates(tmp_path: Path) -> None:
    assert extract_design_summary(tmp_path, "missing-slice") == ""

    slice_dir = tmp_path / ".cw" / "slices" / "slice-a"
    slice_dir.mkdir(parents=True)
    content = (
        "# Slice A\n\n"
        "## Goal\n"
        "Visible line 1\n"
        "<details>\n"
        "<summary>Agent Guardrails</summary>\n"
        "Hidden detail line\n"
        "</details>\n"
        "Visible line 2\n"
        "Visible line 3\n"
        "Visible line 4\n"
    )
    (slice_dir / "design.md").write_text(content, encoding="utf-8")

    summary = extract_design_summary(tmp_path, "slice-a", max_lines=4)
    assert "Hidden detail line" not in summary
    assert "Agent Guardrails" not in summary
    assert "Visible line 1" in summary
    assert "... (truncated)" in summary


def test_verify_design_and_build_artifacts_enforce_contracts(tmp_path: Path) -> None:
    slice_id = "slice-check"
    slice_dir = tmp_path / ".cw" / "slices" / slice_id
    slice_dir.mkdir(parents=True)

    with pytest.raises(AgentContractError) as missing_design:
        verify_design_artifacts(tmp_path, slice_id)
    assert missing_design.value.code == "INVALID_DESIGN_ARTIFACTS"

    (slice_dir / "design.md").write_text("   \n\t ", encoding="utf-8")
    with pytest.raises(AgentContractError) as blank_design:
        verify_design_artifacts(tmp_path, slice_id)
    assert blank_design.value.code == "INVALID_DESIGN_ARTIFACTS"

    (slice_dir / "design.md").write_text("# Valid Design\n", encoding="utf-8")
    verify_design_artifacts(tmp_path, slice_id)

    with pytest.raises(AgentContractError) as missing_build:
        verify_build_artifacts(tmp_path, slice_id)
    assert missing_build.value.code == "INVALID_BUILD_ARTIFACTS"

    (slice_dir / "build-design.md").write_text("   ", encoding="utf-8")
    with pytest.raises(AgentContractError) as blank_build:
        verify_build_artifacts(tmp_path, slice_id)
    assert blank_build.value.code == "INVALID_BUILD_ARTIFACTS"

    (slice_dir / "build-design.md").write_text("# Build\n", encoding="utf-8")
    (slice_dir / "trace.json").write_text("not-json", encoding="utf-8")
    with pytest.raises(AgentContractError) as bad_trace:
        verify_build_artifacts(tmp_path, slice_id)
    assert bad_trace.value.code == "INVALID_BUILD_ARTIFACTS"

    (slice_dir / "trace.json").write_text("[]", encoding="utf-8")
    with pytest.raises(AgentContractError) as array_trace:
        verify_build_artifacts(tmp_path, slice_id)
    assert array_trace.value.code == "INVALID_BUILD_ARTIFACTS"

    (slice_dir / "trace.json").write_text("{}", encoding="utf-8")
    (tmp_path / ".cw" / "state.json").write_text(
        json.dumps({"slices": {slice_id: {"status": "implementing"}}}),
        encoding="utf-8",
    )
    with pytest.raises(AgentContractError) as bad_status:
        verify_build_artifacts(tmp_path, slice_id)
    assert bad_status.value.code == "INVALID_BUILD_ARTIFACTS"

    (tmp_path / ".cw" / "state.json").write_text(
        json.dumps({"slices": {slice_id: {"status": "DONE"}}}),
        encoding="utf-8",
    )
    verify_build_artifacts(tmp_path, slice_id)

    (slice_dir / "design.md").unlink()
    with pytest.raises(AgentContractError) as deleted_design:
        verify_build_artifacts(tmp_path, slice_id)
    assert deleted_design.value.code == "INVALID_BUILD_ARTIFACTS"


def test_git_ops_worktree_outside_dot_git_and_force_stages_ignored_cw(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    init_git_repo(repo_root)
    (repo_root / ".gitignore").write_text(".cw/state.json\n.cw/slices/*/trace.json\n", encoding="utf-8")
    write_slice(repo_root, "slice-a")
    main_head_before = commit_all(repo_root, "init")

    run_id = "20261229-080000-abcdef"
    run_branch = create_run_branch(repo_root, run_id)
    assert run_branch == f"cw-loop/run-{run_id}"

    worktree = create_slice_worktree(repo_root, run_id, run_branch, "slice-a")
    try:
        assert ".git" not in worktree.worktree_path.parts
        assert str(worktree.worktree_path).startswith(str(Path(tempfile.gettempdir()).resolve())) or str(
            worktree.worktree_path
        ).startswith(str(Path(tempfile.gettempdir())))

        write_valid_cw_artifacts(worktree.worktree_path, "slice-a")
        (worktree.worktree_path / "feature.py").write_text("VALUE = 1\n", encoding="utf-8")
        required_paths = (
            ".cw/slices/slice-a/design.md",
            ".cw/slices/slice-a/build-design.md",
            ".cw/slices/slice-a/trace.json",
            ".cw/state.json",
        )
        merge_outcome = commit_and_merge_slice(repo_root, run_branch, worktree, required_paths)
        assert isinstance(merge_outcome, MergeOutcome)
        assert merge_outcome.conflict_merged is False
        merged_sha = merge_outcome.merged_commit
        tree_paths = list_tree_paths(repo_root, merged_sha)
        for rel_path in required_paths:
            assert rel_path in tree_paths
        assert "feature.py" in tree_paths
        assert read_git_ref(repo_root, "refs/heads/main") == main_head_before
        assert read_git_ref(repo_root, f"refs/heads/{run_branch}") == merged_sha
    finally:
        cleanup_slice_worktree(repo_root, worktree)

    assert not worktree.worktree_path.exists()
    assert not worktree.worktree_path.parent.exists()


def test_git_ops_rejects_empty_slice_commit_and_missing_committed_artifacts(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    init_git_repo(repo_root)
    write_slice(repo_root, "slice-a")
    commit_all(repo_root, "init")

    run_id = "20261229-080001-123456"
    run_branch = create_run_branch(repo_root, run_id)
    worktree = create_slice_worktree(repo_root, run_id, run_branch, "slice-a")
    required_paths = (
        ".cw/slices/slice-a/design.md",
        ".cw/slices/slice-a/build-design.md",
        ".cw/slices/slice-a/trace.json",
        ".cw/state.json",
    )
    try:
        with pytest.raises(GitOperationError) as empty_err:
            commit_and_merge_slice(repo_root, run_branch, worktree, required_paths)
        assert empty_err.value.code == "EMPTY_SLICE_COMMIT"

        (worktree.worktree_path / "only_code.py").write_text("X = 1\n", encoding="utf-8")
        with pytest.raises(GitOperationError) as missing_art_err:
            commit_and_merge_slice(repo_root, run_branch, worktree, required_paths)
        assert missing_art_err.value.code == "MISSING_COMMITTED_ARTIFACTS"
    finally:
        cleanup_slice_worktree(repo_root, worktree)


def test_git_ops_supports_agent_pre_committed_slice_and_detects_moved_run_branch(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    init_git_repo(repo_root)
    write_slice(repo_root, "slice-a")
    commit_all(repo_root, "init")

    run_id = "20261229-080002-654321"
    run_branch = create_run_branch(repo_root, run_id)
    worktree = create_slice_worktree(repo_root, run_id, run_branch, "slice-a")
    required_paths = (
        ".cw/slices/slice-a/design.md",
        ".cw/slices/slice-a/build-design.md",
        ".cw/slices/slice-a/trace.json",
        ".cw/state.json",
    )
    try:
        write_valid_cw_artifacts(worktree.worktree_path, "slice-a")
        (worktree.worktree_path / "agent_commit.py").write_text("OK = True\n", encoding="utf-8")
        commit_all(worktree.worktree_path, "agent committed itself")
        merge_outcome = commit_and_merge_slice(repo_root, run_branch, worktree, required_paths)
        assert merge_outcome.conflict_merged is False
        merged_sha = merge_outcome.merged_commit
        assert read_git_ref(repo_root, f"refs/heads/{run_branch}") == merged_sha
    finally:
        cleanup_slice_worktree(repo_root, worktree)

    worktree_two = create_slice_worktree(repo_root, run_id, run_branch, "slice-b")
    try:
        write_valid_cw_artifacts(worktree_two.worktree_path, "slice-b")
        (worktree_two.worktree_path / "b.py").write_text("B = 2\n", encoding="utf-8")
        commit_all(worktree_two.worktree_path, "b commit")
        external_sha = read_git_ref(repo_root, "refs/heads/main")
        subprocess.run(
            ["git", "-C", str(repo_root), "update-ref", f"refs/heads/{run_branch}", external_sha],
            check=True,
        )
        with pytest.raises(GitOperationError) as moved_err:
            commit_and_merge_slice(
                repo_root,
                run_branch,
                worktree_two,
                (
                    ".cw/slices/slice-b/design.md",
                    ".cw/slices/slice-b/build-design.md",
                    ".cw/slices/slice-b/trace.json",
                    ".cw/state.json",
                ),
            )
        assert moved_err.value.code == "MERGE_FAILED"
        assert read_git_ref(repo_root, f"refs/heads/{run_branch}") == external_sha
    finally:
        cleanup_slice_worktree(repo_root, worktree_two)


def write_standard_stub_agent(script_path: Path, log_path: Path | None = None) -> str:
    log_line = ""
    if log_path is not None:
        log_line = (
            f"with open({str(log_path)!r}, 'a', encoding='utf-8') as f:\n"
            "    f.write(json.dumps({'phase': phase, 'slice_id': slice_id, 'feedback': os.environ.get('CW_LOOP_FEEDBACK')}) + '\\n')\n"
        )
    return write_stub_agent(
        script_path,
        f"""
import json, os, sys
from pathlib import Path

phase = os.environ["CW_LOOP_PHASE"]
slice_id = os.environ["CW_LOOP_SLICE_ID"]
worktree = Path(os.environ["CW_LOOP_WORKTREE"])
slice_dir = worktree / ".cw" / "slices" / slice_id
slice_dir.mkdir(parents=True, exist_ok=True)
{log_line}
if phase == "design":
    feedback = os.environ.get("CW_LOOP_FEEDBACK", "")
    extra = f"\\nFeedback applied: {{feedback}}\\n" if feedback != "" else ""
    (slice_dir / "design.md").write_text(f"# Design {{slice_id}}\\n{{extra}}", encoding="utf-8")
elif phase == "build":
    (slice_dir / "build-design.md").write_text(f"# Build {{slice_id}}\\n", encoding="utf-8")
    (slice_dir / "trace.json").write_text(json.dumps({{"schemaVersion": 1, "slice": slice_id}}), encoding="utf-8")
    (worktree / f"{{slice_id.replace('-', '_')}}.py").write_text(f"SLICE = '{{slice_id}}'\\n", encoding="utf-8")
    state_path = worktree / ".cw" / "state.json"
    if state_path.exists():
        state = json.loads(state_path.read_text(encoding="utf-8"))
    else:
        state = {{"schema_version": 1, "slices": {{}}}}
    state.setdefault("slices", {{}})[slice_id] = {{"status": "completed"}}
    state_path.write_text(json.dumps(state), encoding="utf-8")
""",
    )


def test_run_serial_loop_merges_in_topological_order_and_propagates_upstream(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    init_git_repo(repo_root)
    write_slice(repo_root, "slice-01")
    write_slice(repo_root, "slice-02", blocked_by="slice-01")
    main_head_before = commit_all(repo_root, "init")

    stub_script = tmp_path / "agent.py"
    agent_cmd = write_stub_agent(
        stub_script,
        """
import json, os
from pathlib import Path

phase = os.environ["CW_LOOP_PHASE"]
slice_id = os.environ["CW_LOOP_SLICE_ID"]
worktree = Path(os.environ["CW_LOOP_WORKTREE"])
slice_dir = worktree / ".cw" / "slices" / slice_id
slice_dir.mkdir(parents=True, exist_ok=True)

if phase == "design":
    if slice_id == "slice-02":
        upstream_design = worktree / ".cw" / "slices" / "slice-01" / "design.md"
        upstream_code = worktree / "slice_01.py"
        assert upstream_design.is_file(), "upstream design missing"
        assert upstream_code.is_file(), "upstream code missing"
    (slice_dir / "design.md").write_text(f"# Design {slice_id}\\n", encoding="utf-8")
elif phase == "build":
    (slice_dir / "build-design.md").write_text(f"# Build {slice_id}\\n", encoding="utf-8")
    (slice_dir / "trace.json").write_text(json.dumps({"schemaVersion": 1, "slice": slice_id}), encoding="utf-8")
    (worktree / f"{slice_id.replace('-', '_')}.py").write_text(f"SLICE = '{slice_id}'\\n", encoding="utf-8")
    state_path = worktree / ".cw" / "state.json"
    if state_path.exists():
        state = json.loads(state_path.read_text(encoding="utf-8"))
    else:
        state = {"schema_version": 1, "slices": {}}
    state.setdefault("slices", {})[slice_id] = {"status": "completed"}
    state_path.write_text(json.dumps(state), encoding="utf-8")
""",
    )

    seen_interrupts: list[str] = []

    def handler(context: DesignInterruptContext) -> DesignDecision:
        seen_interrupts.append(context.slice_id)
        return DesignDecision(action=DesignDecisionAction.APPROVE)

    scope = build_run_scope(repo_root)
    result = run_loop(
        scope,
        agent_cmd,
        on_design_interrupt=handler,
        on_build_interrupt=fail_on_build_interrupt,
    )

    assert result.status == RunStatus.COMPLETED
    assert result.failed_slices == ()
    assert result.blocked_slices == ()
    assert result.total_slices == 2
    assert seen_interrupts == ["slice-01", "slice-02"]
    assert [record.slice_id for record in result.completed_slices] == ["slice-01", "slice-02"]
    assert read_git_ref(repo_root, "refs/heads/main") == main_head_before


def test_runner_design_interrupt_revise_retry_and_manual_edit_revalidation(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    init_git_repo(repo_root)
    write_slice(repo_root, "slice-01")
    commit_all(repo_root, "init")

    log_path = tmp_path / "calls.jsonl"
    agent_cmd = write_standard_stub_agent(tmp_path / "agent.py", log_path=log_path)

    step = {"count": 0}
    seen_errors: list[str | None] = []

    def handler(context: DesignInterruptContext) -> DesignDecision:
        step["count"] += 1
        seen_errors.append(context.last_error)
        if step["count"] == 1:
            assert context.design_attempt == 1
            return DesignDecision(action=DesignDecisionAction.REVISE, feedback="tighten scope")
        if step["count"] == 2:
            assert context.design_attempt == 2
            assert "Feedback applied: tighten scope" in context.design_summary
            return DesignDecision(action=DesignDecisionAction.RETRY)
        if step["count"] == 3:
            assert context.design_attempt == 3
            context.design_file_path.write_text("   \n", encoding="utf-8")
            return DesignDecision(action=DesignDecisionAction.APPROVE)
        assert context.last_error is not None
        context.design_file_path.write_text("# Manually Edited Design\n", encoding="utf-8")
        return DesignDecision(action=DesignDecisionAction.APPROVE)

    scope = build_run_scope(repo_root)
    result = run_loop(
        scope,
        agent_cmd,
        on_design_interrupt=handler,
        on_build_interrupt=fail_on_build_interrupt,
    )

    assert result.status == RunStatus.COMPLETED
    assert step["count"] == 4
    assert seen_errors[3] is not None
    final_head = read_git_ref(repo_root, f"refs/heads/{result.run_branch}")
    committed_design = read_git_file(repo_root, final_head, ".cw/slices/slice-01/design.md")
    assert committed_design == "# Manually Edited Design\n"

    calls = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    assert [c["phase"] for c in calls] == ["design", "design", "design", "build"]
    assert calls[1]["feedback"] == "tighten scope"
    assert calls[2]["feedback"] is None


def test_runner_design_interrupt_skip_warns_dependents_and_abort_exits(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    init_git_repo(repo_root)
    write_slice(repo_root, "slice-01")
    write_slice(repo_root, "slice-02", blocked_by="slice-01")
    commit_all(repo_root, "init")

    agent_cmd = write_standard_stub_agent(tmp_path / "agent.py")
    events: list[str] = []

    def skip_first_handler(context: DesignInterruptContext) -> DesignDecision:
        if context.slice_id == "slice-01":
            return DesignDecision(action=DesignDecisionAction.SKIP)
        return DesignDecision(action=DesignDecisionAction.APPROVE)

    scope = build_run_scope(repo_root)
    skip_result = run_loop(
        scope,
        agent_cmd,
        on_design_interrupt=skip_first_handler,
        on_build_interrupt=fail_on_build_interrupt,
        on_event=events.append,
    )

    assert skip_result.status == RunStatus.COMPLETED
    assert skip_result.skipped_slices == ("slice-01",)
    assert [r.slice_id for r in skip_result.completed_slices] == ["slice-02"]
    assert any("slice-02" in msg and "slice-01" in msg for msg in events)

    def abort_second_handler(context: DesignInterruptContext) -> DesignDecision:
        if context.slice_id == "slice-01":
            return DesignDecision(action=DesignDecisionAction.APPROVE)
        return DesignDecision(action=DesignDecisionAction.ABORT)

    abort_result = run_loop(
        scope,
        agent_cmd,
        on_design_interrupt=abort_second_handler,
        on_build_interrupt=fail_on_build_interrupt,
    )
    assert abort_result.status == RunStatus.ABORTED
    assert [r.slice_id for r in abort_result.completed_slices] == ["slice-01"]


def test_runner_initial_design_failure_stays_at_interrupt_and_recovers(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    init_git_repo(repo_root)
    write_slice(repo_root, "slice-01")
    initial_sha = commit_all(repo_root, "init")
    subprocess.run(["git", "-C", str(repo_root), "checkout", "--detach", initial_sha], check=True, capture_output=True)

    counter_file = tmp_path / "attempt.txt"
    agent_cmd = write_stub_agent(
        tmp_path / "flaky.py",
        f"""
import json, os, sys
from pathlib import Path

phase = os.environ["CW_LOOP_PHASE"]
slice_id = os.environ["CW_LOOP_SLICE_ID"]
worktree = Path(os.environ["CW_LOOP_WORKTREE"])
slice_dir = worktree / ".cw" / "slices" / slice_id
slice_dir.mkdir(parents=True, exist_ok=True)
counter = Path({str(counter_file)!r})

if phase == "design":
    n = int(counter.read_text()) + 1 if counter.exists() else 1
    counter.write_text(str(n))
    if n == 1:
        sys.stderr.write("transient rate limit")
        sys.exit(1)
    (slice_dir / "design.md").write_text("# Recovered Design\\n", encoding="utf-8")
elif phase == "build":
    (slice_dir / "build-design.md").write_text("# Build\\n", encoding="utf-8")
    (slice_dir / "trace.json").write_text("{{}}", encoding="utf-8")
    (worktree / "s1.py").write_text("OK = 1\\n", encoding="utf-8")
    (worktree / ".cw" / "state.json").write_text(json.dumps({{"slices": {{slice_id: {{"status": "completed"}}}}}}), encoding="utf-8")
""",
    )

    seen: list[str | None] = []

    def handler(context: DesignInterruptContext) -> DesignDecision:
        seen.append(context.last_error)
        if len(seen) == 1:
            assert context.last_error is not None
            assert "rate limit" in context.last_error
            return DesignDecision(action=DesignDecisionAction.RETRY)
        assert context.last_error is None
        return DesignDecision(action=DesignDecisionAction.APPROVE)

    scope = build_run_scope(repo_root)
    result = run_loop(
        scope,
        agent_cmd,
        on_design_interrupt=handler,
        on_build_interrupt=fail_on_build_interrupt,
    )

    assert result.status == RunStatus.COMPLETED
    assert len(seen) == 2
    assert read_git_ref(repo_root, "HEAD") == initial_sha


def test_runner_quit_and_resume_with_worktree_self_healing(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    init_git_repo(repo_root)
    write_slice(repo_root, "slice-01")
    write_slice(repo_root, "slice-02", blocked_by="slice-01")
    commit_all(repo_root, "init")

    log_path = tmp_path / "calls.jsonl"
    agent_cmd = write_standard_stub_agent(tmp_path / "agent.py", log_path=log_path)

    paused_design_path: dict[str, Path] = {}

    def quit_on_second(context: DesignInterruptContext) -> DesignDecision:
        if context.slice_id == "slice-01":
            return DesignDecision(action=DesignDecisionAction.APPROVE)
        paused_design_path["path"] = context.design_file_path
        return DesignDecision(action=DesignDecisionAction.QUIT)

    scope = build_run_scope(repo_root)
    first_result = run_loop(
        scope,
        agent_cmd,
        on_design_interrupt=quit_on_second,
        on_build_interrupt=fail_on_build_interrupt,
    )
    assert first_result.status == RunStatus.PAUSED
    assert first_result.paused_slice_id == "slice-02"
    assert [r.slice_id for r in first_result.completed_slices] == ["slice-01"]
    assert paused_design_path["path"].is_file()

    # Simulate OS /tmp cleanup deleting the paused worktree directory externally.
    worktree_dir = paused_design_path["path"].parents[3]
    shutil.rmtree(worktree_dir)
    assert not worktree_dir.exists()

    resume_events: list[str] = []
    resumed = resume_run(
        repo_root=repo_root,
        on_design_interrupt=approve_all,
        on_build_interrupt=fail_on_build_interrupt,
        run_id=first_result.run_id,
        on_event=resume_events.append,
    )

    assert resumed.status == RunStatus.COMPLETED
    assert [r.slice_id for r in resumed.completed_slices] == ["slice-01", "slice-02"]
    assert any("missing" in msg.lower() or "recreat" in msg.lower() for msg in resume_events)

    # Verify slice-01 was NOT re-run and slice-02 design was restored from snapshot without re-running design.
    calls = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    assert [(c["slice_id"], c["phase"]) for c in calls] == [
        ("slice-01", "design"),
        ("slice-01", "build"),
        ("slice-02", "design"),
        ("slice-02", "build"),
    ]


def test_runner_crash_recovery_for_designing_design_approved_and_building(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    init_git_repo(repo_root)
    write_slice(repo_root, "slice-01")
    commit_all(repo_root, "init")

    log_path = tmp_path / "calls.jsonl"
    agent_cmd = write_standard_stub_agent(tmp_path / "agent.py", log_path=log_path)

    # 1. Crashed in DESIGN_APPROVED: resume must skip design & Interrupt and run build directly.
    run_id_approved = "20261229-090100-aaa111"
    run_branch_approved = create_run_branch(repo_root, run_id_approved)
    base_sha = resolve_branch_commit(repo_root, run_branch_approved)
    queued = (PlannedSlice(slice_id="slice-01", blocked_by=(), classification=SliceClassification.PENDING),)
    create_run_checkpoint(repo_root, run_id_approved, run_branch_approved, agent_cmd, queued)
    save_slice_checkpoint(
        repo_root,
        run_id_approved,
        SliceState(
            slice_id="slice-01",
            order_index=0,
            blocked_by=(),
            status=SliceStatus.DESIGN_APPROVED,
            design_attempts=1,
            build_attempts=0,
            worktree_path=str(tmp_path / "gone-worktree"),
            slice_branch=f"cw-loop/work-{run_id_approved}-slice-01",
            base_commit=base_sha,
            merged_commit=None,
            design_snapshot="# Approved Snapshot\n",
            last_feedback=None,
            error_code=None,
            error_message=None,
        ),
    )

    interrupt_called = {"count": 0}

    def fail_if_interrupt_called(_context: DesignInterruptContext) -> DesignDecision:
        interrupt_called["count"] += 1
        return DesignDecision(action=DesignDecisionAction.APPROVE)

    resumed_approved = resume_run(
        repo_root=repo_root,
        on_design_interrupt=fail_if_interrupt_called,
        on_build_interrupt=fail_on_build_interrupt,
        run_id=run_id_approved,
    )
    assert resumed_approved.status == RunStatus.COMPLETED
    assert interrupt_called["count"] == 0
    calls = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    assert [(c["slice_id"], c["phase"]) for c in calls] == [("slice-01", "build")]

    # 2. Crashed in BUILDING: resume must recreate clean worktree from snapshot and re-run build directly.
    log_path.write_text("", encoding="utf-8")
    run_id_building = "20261229-090200-bbb222"
    run_branch_building = create_run_branch(repo_root, run_id_building)
    create_run_checkpoint(repo_root, run_id_building, run_branch_building, agent_cmd, queued)
    save_slice_checkpoint(
        repo_root,
        run_id_building,
        SliceState(
            slice_id="slice-01",
            order_index=0,
            blocked_by=(),
            status=SliceStatus.BUILDING,
            design_attempts=1,
            build_attempts=1,
            worktree_path=str(tmp_path / "gone-worktree-2"),
            slice_branch=f"cw-loop/work-{run_id_building}-slice-01",
            base_commit=base_sha,
            merged_commit=None,
            design_snapshot="# Building Snapshot\n",
            last_feedback=None,
            error_code=None,
            error_message=None,
        ),
    )
    resumed_building = resume_run(
        repo_root=repo_root,
        on_design_interrupt=fail_if_interrupt_called,
        on_build_interrupt=fail_on_build_interrupt,
        run_id=run_id_building,
    )
    assert resumed_building.status == RunStatus.COMPLETED
    assert interrupt_called["count"] == 0
    calls_building = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    assert [(c["slice_id"], c["phase"]) for c in calls_building] == [("slice-01", "build")]

    # 3. Crashed in DESIGNING: resume must re-run design and enter Interrupt.
    log_path.write_text("", encoding="utf-8")
    run_id_designing = "20261229-090300-ccc333"
    run_branch_designing = create_run_branch(repo_root, run_id_designing)
    create_run_checkpoint(repo_root, run_id_designing, run_branch_designing, agent_cmd, queued)
    save_slice_checkpoint(
        repo_root,
        run_id_designing,
        SliceState(
            slice_id="slice-01",
            order_index=0,
            blocked_by=(),
            status=SliceStatus.DESIGNING,
            design_attempts=0,
            build_attempts=0,
            worktree_path=str(tmp_path / "gone-worktree-3"),
            slice_branch=f"cw-loop/work-{run_id_designing}-slice-01",
            base_commit=base_sha,
            merged_commit=None,
            design_snapshot=None,
            last_feedback=None,
            error_code=None,
            error_message=None,
        ),
    )
    resumed_designing = resume_run(
        repo_root=repo_root,
        on_design_interrupt=fail_if_interrupt_called,
        on_build_interrupt=fail_on_build_interrupt,
        run_id=run_id_designing,
    )
    assert resumed_designing.status == RunStatus.COMPLETED
    assert interrupt_called["count"] == 1
    calls_designing = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    assert [(c["slice_id"], c["phase"]) for c in calls_designing] == [("slice-01", "design"), ("slice-01", "build")]
    with pytest.raises(CheckpointError) as done_err:
        load_run_checkpoint(repo_root, run_id_designing)
    assert done_err.value.code == "RUN_NOT_RESUMABLE"


def test_format_agent_failure_detail_and_env_stdin_contract(tmp_path: Path) -> None:
    assert format_agent_failure_detail("", "   \n") == ""

    only_stderr_lines = [f"err-{index}" for index in range(1, 31)]
    only_stderr = format_agent_failure_detail("\n".join(only_stderr_lines), "")
    assert "err-30" in only_stderr
    assert "err-1\n" not in only_stderr
    assert len(only_stderr.splitlines()) <= 20
    assert len(only_stderr) <= 2000

    only_stdout_text = "x" * 2500 + "\nTAIL_MARKER"
    only_stdout = format_agent_failure_detail("", only_stdout_text)
    assert "TAIL_MARKER" in only_stdout
    assert len(only_stdout) <= 2000

    both_stderr = "\n".join(f"warn-{index}" for index in range(1, 15))
    both_stdout = "\n".join(f"test-{index}" for index in range(1, 25))
    merged = format_agent_failure_detail(both_stderr, both_stdout)
    assert "stderr:" in merged
    assert "stdout:" in merged
    assert "warn-14" in merged
    assert "test-24" in merged
    assert len(merged.splitlines()) <= 20
    assert len(merged) <= 2000

    worktree_dir = tmp_path / "wt"
    worktree_dir.mkdir()
    capture_path = tmp_path / "build_capture.json"
    stub_cmd = write_stub_agent(
        tmp_path / "capture_build.py",
        f"""
import json, os, sys
from pathlib import Path
payload = {{
    "stdin": sys.stdin.read(),
    "feedback": os.environ.get("CW_LOOP_FEEDBACK"),
    "failure_summary": os.environ.get("CW_LOOP_FAILURE_SUMMARY"),
}}
Path({str(capture_path)!r}).write_text(json.dumps(payload), encoding="utf-8")
""",
    )
    build_invocation = AgentInvocation(
        phase=AgentPhase.BUILD,
        slice_id="slice-a",
        worktree_path=worktree_dir,
        run_branch="cw-loop/run-test",
        repo_root=tmp_path,
        feedback="design feedback should stay separate",
        failure_summary="[AGENT_EXECUTION_FAILED] pytest failed: test_login",
    )
    run_headless_agent(stub_cmd, build_invocation)
    captured = json.loads(capture_path.read_text(encoding="utf-8"))
    assert captured["failure_summary"] == "[AGENT_EXECUTION_FAILED] pytest failed: test_login"
    assert "Previous Build Failure Summary:" in captured["stdin"]
    assert "test_login" in captured["stdin"]
    assert "Revision Feedback:" not in captured["stdin"]

    design_invocation = AgentInvocation(
        phase=AgentPhase.DESIGN,
        slice_id="slice-a",
        worktree_path=worktree_dir,
        run_branch="cw-loop/run-test",
        repo_root=tmp_path,
        failure_summary="must not leak into design",
    )
    run_headless_agent(stub_cmd, design_invocation)
    design_captured = json.loads(capture_path.read_text(encoding="utf-8"))
    assert design_captured["failure_summary"] is None
    assert "Previous Build Failure Summary:" not in design_captured["stdin"]


def test_runner_build_auto_retry_succeeds_without_interrupt_and_restores_design(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    init_git_repo(repo_root)
    write_slice(repo_root, "slice-a")
    main_head_before = commit_all(repo_root, "init")

    log_path = tmp_path / "build_calls.jsonl"
    agent_cmd = write_stub_agent(
        tmp_path / "flaky_build.py",
        f"""
import json, os, sys
from pathlib import Path

phase = os.environ["CW_LOOP_PHASE"]
slice_id = os.environ["CW_LOOP_SLICE_ID"]
worktree = Path(os.environ["CW_LOOP_WORKTREE"])
slice_dir = worktree / ".cw" / "slices" / slice_id
slice_dir.mkdir(parents=True, exist_ok=True)
log_path = Path({str(log_path)!r})

if phase == "design":
    (slice_dir / "design.md").write_text("# Approved Slice A Design\\n", encoding="utf-8")
elif phase == "build":
    existing = log_path.read_text(encoding="utf-8").splitlines() if log_path.exists() else []
    attempt = len(existing) + 1
    entry = {{
        "attempt": attempt,
        "failure_summary": os.environ.get("CW_LOOP_FAILURE_SUMMARY"),
        "stdin": sys.stdin.read(),
        "design_text": (slice_dir / "design.md").read_text(encoding="utf-8"),
    }}
    with log_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry) + "\\n")
    if attempt == 1:
        # Simulate dirty build deleting approved design.md before exiting non-zero with stdout details + stderr warning.
        (slice_dir / "design.md").unlink()
        sys.stderr.write("DeprecationWarning: minor warning\\n")
        sys.stdout.write("FAILED tests/test_login.py::test_auth\\nAssertionError: 401 != 200\\n")
        sys.exit(1)
    (slice_dir / "build-design.md").write_text("# Build A\\n", encoding="utf-8")
    (slice_dir / "trace.json").write_text(json.dumps({{"schemaVersion": 1, "slice": slice_id}}), encoding="utf-8")
    (worktree / "slice_a.py").write_text("VALUE = 1\\n", encoding="utf-8")
    (worktree / ".cw" / "state.json").write_text(json.dumps({{"slices": {{slice_id: {{"status": "completed"}}}}}}), encoding="utf-8")
""",
    )

    events: list[str] = []
    scope = build_run_scope(repo_root)
    result = run_loop(
        scope,
        agent_cmd,
        on_design_interrupt=approve_all,
        on_build_interrupt=fail_on_build_interrupt,
        on_event=events.append,
    )

    assert result.status == RunStatus.COMPLETED
    assert result.failed_slices == ()
    assert result.blocked_slices == ()
    assert [r.slice_id for r in result.completed_slices] == ["slice-a"]
    assert read_git_ref(repo_root, "refs/heads/main") == main_head_before

    build_calls = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    assert len(build_calls) == 2
    assert build_calls[0]["failure_summary"] is None
    assert build_calls[1]["failure_summary"] is not None
    assert "test_auth" in build_calls[1]["failure_summary"]
    assert "DeprecationWarning" in build_calls[1]["failure_summary"]
    assert "Previous Build Failure Summary:" in build_calls[1]["stdin"]
    assert build_calls[1]["design_text"] == "# Approved Slice A Design\n"
    assert any("retrying once" in msg for msg in events)

    final_head = read_git_ref(repo_root, f"refs/heads/{result.run_branch}")
    assert read_git_file(repo_root, final_head, ".cw/slices/slice-a/design.md") == "# Approved Slice A Design\n"


def test_runner_double_build_failure_manual_retry_defer_isolation_and_resume_unblock(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    init_git_repo(repo_root)
    write_slice(repo_root, "slice-a")
    write_slice(repo_root, "slice-b", blocked_by="slice-a")
    write_slice(repo_root, "slice-c", blocked_by="slice-b")
    write_slice(repo_root, "slice-d")
    main_head_before = commit_all(repo_root, "init")

    control_file = tmp_path / "allow_a.txt"
    control_file.write_text("fail", encoding="utf-8")
    calls_log = tmp_path / "dag_calls.jsonl"
    agent_cmd = write_stub_agent(
        tmp_path / "dag_agent.py",
        f"""
import json, os, sys
from pathlib import Path

phase = os.environ["CW_LOOP_PHASE"]
slice_id = os.environ["CW_LOOP_SLICE_ID"]
worktree = Path(os.environ["CW_LOOP_WORKTREE"])
slice_dir = worktree / ".cw" / "slices" / slice_id
slice_dir.mkdir(parents=True, exist_ok=True)
calls_log = Path({str(calls_log)!r})
allow_a = Path({str(control_file)!r}).read_text(encoding="utf-8").strip()

with calls_log.open("a", encoding="utf-8") as handle:
    handle.write(json.dumps({{
        "phase": phase,
        "slice_id": slice_id,
        "failure_summary": os.environ.get("CW_LOOP_FAILURE_SUMMARY"),
        "has_d": (worktree / "slice_d.py").is_file(),
    }}) + "\\n")

if phase == "design":
    (slice_dir / "design.md").write_text(f"# Design {{slice_id}}\\n", encoding="utf-8")
elif phase == "build":
    if slice_id == "slice-a" and allow_a != "ok":
        # Missing build-design.md fails artifact verification cleanly.
        sys.exit(0)
    (slice_dir / "build-design.md").write_text(f"# Build {{slice_id}}\\n", encoding="utf-8")
    (slice_dir / "trace.json").write_text(json.dumps({{"schemaVersion": 1, "slice": slice_id}}), encoding="utf-8")
    (worktree / f"{{slice_id.replace('-', '_')}}.py").write_text(f"SLICE = '{{slice_id}}'\\n", encoding="utf-8")
    state_path = worktree / ".cw" / "state.json"
    if state_path.exists():
        state = json.loads(state_path.read_text(encoding="utf-8"))
    else:
        state = {{"schema_version": 1, "slices": {{}}}}
    state.setdefault("slices", {{}})[slice_id] = {{"status": "completed"}}
    state_path.write_text(json.dumps(state), encoding="utf-8")
""",
    )

    # First run: slice-a fails attempts 1 & 2 -> manual retry fails attempt 3 (no extra auto-retry!) -> defer -> slice-d succeeds -> run pauses.
    seen_build_interrupts: list[BuildInterruptContext] = []

    def first_build_handler(context: BuildInterruptContext) -> BuildDecision:
        seen_build_interrupts.append(context)
        if len(seen_build_interrupts) == 1:
            assert context.slice_id == "slice-a"
            assert context.build_attempts == 2
            assert context.blocked_downstream == ("slice-b", "slice-c")
            assert "INVALID_BUILD_ARTIFACTS" in context.failure_summary
            return BuildDecision(action=BuildDecisionAction.RETRY)
        assert context.slice_id == "slice-a"
        assert context.build_attempts == 3
        return BuildDecision(action=BuildDecisionAction.DEFER)

    scope = build_run_scope(repo_root)
    paused_result = run_loop(
        scope,
        agent_cmd,
        on_design_interrupt=approve_all,
        on_build_interrupt=first_build_handler,
    )

    assert paused_result.status == RunStatus.PAUSED
    assert [r.slice_id for r in paused_result.completed_slices] == ["slice-d"]
    assert paused_result.failed_slices == ("slice-a",)
    assert paused_result.blocked_slices == ("slice-b", "slice-c")
    assert paused_result.total_slices == 4
    assert read_git_ref(repo_root, "refs/heads/main") == main_head_before

    # Check slice-b and slice-c were never designed or built while slice-a was failed.
    first_calls = [json.loads(line) for line in calls_log.read_text(encoding="utf-8").splitlines()]
    assert not any(c["slice_id"] in {"slice-b", "slice-c"} for c in first_calls)
    a_builds = [c for c in first_calls if c["slice_id"] == "slice-a" and c["phase"] == "build"]
    assert len(a_builds) == 3

    # Ensure no leftover temp worktrees exist after pause with deferred failed slice.
    worktree_list = subprocess.check_output(
        ["git", "-C", str(repo_root), "worktree", "list", "--porcelain"],
        text=True,
    )
    assert worktree_list.count("worktree ") == 1

    # Resume in a new call: defer does NOT persist, so slice-a Build Failure Interrupt re-appears.
    control_file.write_text("ok", encoding="utf-8")
    resumed_interrupts: list[BuildInterruptContext] = []

    def second_build_handler(context: BuildInterruptContext) -> BuildDecision:
        resumed_interrupts.append(context)
        return BuildDecision(action=BuildDecisionAction.RETRY)

    resumed_result = resume_run(
        repo_root=repo_root,
        on_design_interrupt=approve_all,
        on_build_interrupt=second_build_handler,
        run_id=paused_result.run_id,
    )

    assert resumed_result.status == RunStatus.COMPLETED
    assert len(resumed_interrupts) == 1
    assert resumed_interrupts[0].slice_id == "slice-a"
    assert resumed_interrupts[0].build_attempts == 3
    assert [r.slice_id for r in resumed_result.completed_slices] == ["slice-a", "slice-b", "slice-c", "slice-d"]
    assert resumed_result.failed_slices == ()
    assert resumed_result.blocked_slices == ()

    # Verify retried slice-a ran on latest Run Branch containing slice-d and unblocked slice-b -> slice-c in order.
    all_calls = [json.loads(line) for line in calls_log.read_text(encoding="utf-8").splitlines()]
    a_retry_call = [c for c in all_calls if c["slice_id"] == "slice-a" and c["phase"] == "build"][-1]
    assert a_retry_call["has_d"] is True
    build_order = [(c["slice_id"], c["phase"]) for c in all_calls if c["slice_id"] in {"slice-b", "slice-c"}]
    assert build_order == [
        ("slice-b", "design"),
        ("slice-b", "build"),
        ("slice-c", "design"),
        ("slice-c", "build"),
    ]


def test_runner_build_interrupt_skip_abort_quit_and_crash_attempt_accounting(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    init_git_repo(repo_root)
    write_slice(repo_root, "slice-a")
    write_slice(repo_root, "slice-b", blocked_by="slice-a")
    commit_all(repo_root, "init")

    always_fail_cmd = write_stub_agent(
        tmp_path / "always_fail.py",
        """
import os, sys
from pathlib import Path
phase = os.environ["CW_LOOP_PHASE"]
slice_id = os.environ["CW_LOOP_SLICE_ID"]
worktree = Path(os.environ["CW_LOOP_WORKTREE"])
slice_dir = worktree / ".cw" / "slices" / slice_id
slice_dir.mkdir(parents=True, exist_ok=True)
if phase == "design":
    (slice_dir / "design.md").write_text(f"# Design {slice_id}\\n", encoding="utf-8")
elif phase == "build":
    if slice_id == "slice-a":
        sys.stderr.write("fatal build bug")
        sys.exit(2)
    import json
    (slice_dir / "build-design.md").write_text("# Build\\n", encoding="utf-8")
    (slice_dir / "trace.json").write_text("{}", encoding="utf-8")
    (worktree / f"{slice_id.replace('-', '_')}.py").write_text("OK = 1\\n", encoding="utf-8")
    (worktree / ".cw" / "state.json").write_text(json.dumps({"slices": {slice_id: {"status": "completed"}}}), encoding="utf-8")
""",
    )

    scope = build_run_scope(repo_root)
    skip_events: list[str] = []
    skip_result = run_loop(
        scope,
        always_fail_cmd,
        on_design_interrupt=approve_all,
        on_build_interrupt=lambda _ctx: BuildDecision(action=BuildDecisionAction.SKIP),
        on_event=skip_events.append,
    )
    assert skip_result.status == RunStatus.COMPLETED
    assert skip_result.skipped_slices == ("slice-a",)
    assert [r.slice_id for r in skip_result.completed_slices] == ["slice-b"]
    assert any("slice-b" in msg and "slice-a" in msg for msg in skip_events)

    abort_result = run_loop(
        scope,
        always_fail_cmd,
        on_design_interrupt=approve_all,
        on_build_interrupt=lambda _ctx: BuildDecision(action=BuildDecisionAction.ABORT),
    )
    assert abort_result.status == RunStatus.ABORTED

    quit_result = run_loop(
        scope,
        always_fail_cmd,
        on_design_interrupt=approve_all,
        on_build_interrupt=lambda _ctx: BuildDecision(action=BuildDecisionAction.QUIT),
    )
    assert quit_result.status == RunStatus.PAUSED
    assert quit_result.failed_slices == ("slice-a",)

    # Crash recovery [EC5]: BUILDING with build_attempts=1 retains 1 auto-retry (total 2 attempts before Interrupt).
    run_id_c1 = "20261229-091100-aaa111"
    run_branch_c1 = create_run_branch(repo_root, run_id_c1)
    base_sha = resolve_branch_commit(repo_root, run_branch_c1)
    queued_a = (PlannedSlice(slice_id="slice-a", blocked_by=(), classification=SliceClassification.PENDING),)
    create_run_checkpoint(repo_root, run_id_c1, run_branch_c1, always_fail_cmd, queued_a)
    save_slice_checkpoint(
        repo_root,
        run_id_c1,
        SliceState(
            slice_id="slice-a",
            order_index=0,
            blocked_by=(),
            status=SliceStatus.BUILDING,
            design_attempts=1,
            build_attempts=1,
            worktree_path=None,
            slice_branch=None,
            base_commit=base_sha,
            merged_commit=None,
            design_snapshot="# Design slice-a\n",
            last_feedback=None,
            error_code=None,
            error_message=None,
        ),
    )
    seen_c1: list[int] = []

    def record_c1(ctx: BuildInterruptContext) -> BuildDecision:
        seen_c1.append(ctx.build_attempts)
        return BuildDecision(action=BuildDecisionAction.QUIT)

    resume_run(repo_root, approve_all, record_c1, run_id=run_id_c1)
    assert seen_c1 == [2]

    # Crash recovery [EC5]: BUILDING with build_attempts=2 stops at 2 (zero extra auto-retry).
    run_id_c2 = "20261229-091200-bbb222"
    run_branch_c2 = create_run_branch(repo_root, run_id_c2)
    create_run_checkpoint(repo_root, run_id_c2, run_branch_c2, always_fail_cmd, queued_a)
    save_slice_checkpoint(
        repo_root,
        run_id_c2,
        SliceState(
            slice_id="slice-a",
            order_index=0,
            blocked_by=(),
            status=SliceStatus.BUILDING,
            design_attempts=1,
            build_attempts=2,
            worktree_path=None,
            slice_branch=None,
            base_commit=base_sha,
            merged_commit=None,
            design_snapshot="# Design slice-a\n",
            last_feedback=None,
            error_code="AGENT_EXECUTION_FAILED",
            error_message="attempt 1 failed",
        ),
    )
    seen_c2: list[int] = []

    def record_c2(ctx: BuildInterruptContext) -> BuildDecision:
        seen_c2.append(ctx.build_attempts)
        return BuildDecision(action=BuildDecisionAction.QUIT)

    resume_run(repo_root, approve_all, record_c2, run_id=run_id_c2)
    assert seen_c2 == [2]


def test_runner_merge_git_error_skips_auto_retry_and_worktree_error_propagates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    init_git_repo(repo_root)
    write_slice(repo_root, "slice-a")
    commit_all(repo_root, "init")

    log_path = tmp_path / "merge_calls.txt"
    agent_cmd = write_stub_agent(
        tmp_path / "good_agent.py",
        f"""
import json, os
from pathlib import Path
phase = os.environ["CW_LOOP_PHASE"]
slice_id = os.environ["CW_LOOP_SLICE_ID"]
worktree = Path(os.environ["CW_LOOP_WORKTREE"])
slice_dir = worktree / ".cw" / "slices" / slice_id
slice_dir.mkdir(parents=True, exist_ok=True)
with open({str(log_path)!r}, "a", encoding="utf-8") as handle:
    handle.write(f"{{phase}}\\n")
if phase == "design":
    (slice_dir / "design.md").write_text("# Design\\n", encoding="utf-8")
elif phase == "build":
    (slice_dir / "build-design.md").write_text("# Build\\n", encoding="utf-8")
    (slice_dir / "trace.json").write_text("{{}}", encoding="utf-8")
    (worktree / "a.py").write_text("A = 1\\n", encoding="utf-8")
    (worktree / ".cw" / "state.json").write_text(json.dumps({{"slices": {{slice_id: {{"status": "completed"}}}}}}), encoding="utf-8")
""",
    )

    import cw_loop.runner as runner_module

    def fail_merge(*_args: object, **_kwargs: object) -> str:
        raise GitOperationError("MERGE_FAILED", "simulated fast-forward rejection")

    monkeypatch.setattr(runner_module, "commit_and_merge_slice", fail_merge)
    seen_merge_interrupts: list[BuildInterruptContext] = []

    def capture_merge_interrupt(ctx: BuildInterruptContext) -> BuildDecision:
        seen_merge_interrupts.append(ctx)
        return BuildDecision(action=BuildDecisionAction.QUIT)

    scope = build_run_scope(repo_root)
    result = run_loop(scope, agent_cmd, approve_all, capture_merge_interrupt)
    assert result.status == RunStatus.PAUSED
    assert len(seen_merge_interrupts) == 1
    assert seen_merge_interrupts[0].build_attempts == 1
    assert "MERGE_FAILED" in seen_merge_interrupts[0].failure_summary
    assert log_path.read_text(encoding="utf-8").splitlines() == ["design", "build"]

    # Non-build GitOperationError (create_slice_worktree failure) propagates directly without SliceStatus.FAILED.
    def fail_worktree(*_args: object, **_kwargs: object) -> object:
        raise GitOperationError("WORKTREE_CREATE_FAILED", "disk full")

    monkeypatch.setattr(runner_module, "create_slice_worktree", fail_worktree)
    with pytest.raises(GitOperationError) as wt_err:
        run_loop(scope, agent_cmd, approve_all, capture_merge_interrupt)
    assert wt_err.value.code == "WORKTREE_CREATE_FAILED"


def test_agent_log_file_appends_stdout_stderr_and_oserror(tmp_path: Path) -> None:
    worktree_dir = tmp_path / "wt"
    worktree_dir.mkdir()
    log_file = tmp_path / "logs" / "run-1" / "slice-a.log"
    agent_cmd = write_stub_agent(
        tmp_path / "noisy.py",
        "import sys; sys.stdout.write('hello-out\\n'); sys.stderr.write('hello-err\\n')\n",
    )
    invocation = AgentInvocation(
        phase=AgentPhase.DESIGN,
        slice_id="slice-a",
        worktree_path=worktree_dir,
        run_branch="cw-loop/run-1",
        repo_root=tmp_path,
        log_path=log_file,
    )
    run_headless_agent(agent_cmd, invocation)
    with pytest.raises(AgentContractError):
        run_headless_agent("/nonexistent/cw-loop-missing-binary", invocation)

    content = log_file.read_text(encoding="utf-8")
    assert "phase=design slice=slice-a" in content
    assert "hello-out" in content
    assert "hello-err" in content
    assert "exit_code=0" in content
    assert "exit_code=OSError" in content


def test_git_ops_concurrent_merge_resolves_state_json_and_aborts_code_conflict(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    init_git_repo(repo_root)
    (repo_root / "shared.py").write_text("VALUE = 0\n", encoding="utf-8")
    (repo_root / ".cw").mkdir(parents=True, exist_ok=True)
    (repo_root / ".cw" / "state.json").write_text(json.dumps({"schema_version": 1, "slices": {}}, indent=2) + "\n", encoding="utf-8")
    write_slice(repo_root, "slice-a")
    write_slice(repo_root, "slice-b")
    write_slice(repo_root, "slice-c")
    commit_all(repo_root, "init")

    run_id = "20261229-100000-merge1"
    run_branch = create_run_branch(repo_root, run_id)
    wt_a = create_slice_worktree(repo_root, run_id, run_branch, "slice-a")
    wt_b = create_slice_worktree(repo_root, run_id, run_branch, "slice-b")
    wt_c = create_slice_worktree(repo_root, run_id, run_branch, "slice-c")
    try:
        # Both A and B update .cw/state.json and disjoint code files -> deterministic state.json merge succeeds.
        write_valid_cw_artifacts(wt_a.worktree_path, "slice-a")
        (wt_a.worktree_path / "a.py").write_text("A = 1\n", encoding="utf-8")
        (wt_a.worktree_path / "shared.py").write_text("VALUE = 1\n", encoding="utf-8")
        merged_a = commit_and_merge_slice(
            repo_root,
            run_branch,
            wt_a,
            (
                ".cw/slices/slice-a/design.md",
                ".cw/slices/slice-a/build-design.md",
                ".cw/slices/slice-a/trace.json",
                ".cw/state.json",
            ),
        ).merged_commit

        write_valid_cw_artifacts(wt_b.worktree_path, "slice-b")
        (wt_b.worktree_path / "b.py").write_text("B = 2\n", encoding="utf-8")
        merged_b_outcome = commit_and_merge_slice(
            repo_root,
            run_branch,
            wt_b,
            (
                ".cw/slices/slice-b/design.md",
                ".cw/slices/slice-b/build-design.md",
                ".cw/slices/slice-b/trace.json",
                ".cw/state.json",
            ),
        )
        assert merged_b_outcome.conflict_merged is False
        merged_b = merged_b_outcome.merged_commit
        assert merged_b != merged_a
        merged_state_text = read_git_file(repo_root, merged_b, ".cw/state.json")
        merged_state = json.loads(merged_state_text)
        assert merged_state["slices"]["slice-a"]["status"] == "completed"
        assert merged_state["slices"]["slice-b"]["status"] == "completed"

        # C modifies shared.py concurrently with A -> real code conflict aborts cleanly and raises MERGE_FAILED.
        write_valid_cw_artifacts(wt_c.worktree_path, "slice-c")
        (wt_c.worktree_path / "shared.py").write_text("VALUE = 999\n", encoding="utf-8")
        with pytest.raises(GitOperationError) as conflict_err:
            commit_and_merge_slice(
                repo_root,
                run_branch,
                wt_c,
                (
                    ".cw/slices/slice-c/design.md",
                    ".cw/slices/slice-c/build-design.md",
                    ".cw/slices/slice-c/trace.json",
                    ".cw/state.json",
                ),
            )
        assert conflict_err.value.code == "MERGE_FAILED"
        assert read_git_ref(repo_root, f"refs/heads/{run_branch}") == merged_b
        merge_head_check = subprocess.run(
            ["git", "-C", str(wt_c.worktree_path), "rev-parse", "--verify", "-q", "MERGE_HEAD"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert merge_head_check.returncode != 0
        unmerged_files = subprocess.check_output(
            ["git", "-C", str(wt_c.worktree_path), "diff", "--name-only", "--diff-filter=U"],
            text=True,
        ).strip()
        assert unmerged_files == ""
    finally:
        cleanup_slice_worktree(repo_root, wt_a)
        cleanup_slice_worktree(repo_root, wt_b)
        cleanup_slice_worktree(repo_root, wt_c)


def test_runner_parallel_design_and_disjoint_build_overlap_with_isolated_logs(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    init_git_repo(repo_root)
    write_slice(repo_root, "slice-a")
    write_slice(repo_root, "slice-b")
    main_head_before = commit_all(repo_root, "init")

    barrier_dir = tmp_path / "barriers"
    barrier_dir.mkdir()
    agent_cmd = write_stub_agent(
        tmp_path / "parallel_stub.py",
        f"""
import json, os, sys, time
from pathlib import Path

phase = os.environ["CW_LOOP_PHASE"]
slice_id = os.environ["CW_LOOP_SLICE_ID"]
worktree = Path(os.environ["CW_LOOP_WORKTREE"])
slice_dir = worktree / ".cw" / "slices" / slice_id
slice_dir.mkdir(parents=True, exist_ok=True)
barrier_dir = Path({str(barrier_dir)!r})

sys.stdout.write(f"RAW_STDOUT_{{phase}}_{{slice_id}}\\n")
sys.stderr.write(f"RAW_STDERR_{{phase}}_{{slice_id}}\\n")

marker = barrier_dir / f"{{phase}}_{{slice_id}}.ready"
marker.write_text("ready", encoding="utf-8")
other_id = "slice-b" if slice_id == "slice-a" else "slice-a"
other_marker = barrier_dir / f"{{phase}}_{{other_id}}.ready"
deadline = time.monotonic() + 5.0
while time.monotonic() < deadline and not other_marker.exists():
    time.sleep(0.02)
assert other_marker.exists(), f"{{phase}} did not overlap for {{slice_id}}"

if phase == "design":
    target = "src/a.py" if slice_id == "slice-a" else "src/b.py"
    (slice_dir / "design.md").write_text(
        f"# Design {{slice_id}}\\n\\n## Architecture & Data\\n\\n### Blast Radius\\n\\n- Added\\n  - `{{target}}` — isolated\\n",
        encoding="utf-8",
    )
elif phase == "build":
    (slice_dir / "build-design.md").write_text(f"# Build {{slice_id}}\\n", encoding="utf-8")
    (slice_dir / "trace.json").write_text(json.dumps({{"schemaVersion": 1, "slice": slice_id}}), encoding="utf-8")
    src_dir = worktree / "src"
    src_dir.mkdir(parents=True, exist_ok=True)
    name = "a.py" if slice_id == "slice-a" else "b.py"
    (src_dir / name).write_text(f"SLICE = '{{slice_id}}'\\n", encoding="utf-8")
    state_path = worktree / ".cw" / "state.json"
    if state_path.exists():
        state = json.loads(state_path.read_text(encoding="utf-8"))
    else:
        state = {{"schema_version": 1, "slices": {{}}}}
    state.setdefault("slices", {{}})[slice_id] = {{"status": "completed"}}
    state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")
""",
    )

    events: list[str] = []
    interrupt_log_paths: dict[str, Path] = {}
    interrupt_order: list[str] = []

    def design_handler(ctx: DesignInterruptContext) -> DesignDecision:
        interrupt_order.append(ctx.slice_id)
        assert ctx.log_path is not None
        interrupt_log_paths[ctx.slice_id] = ctx.log_path
        # Both designs must already have settled before the first Interrupt runs.
        assert (barrier_dir / "design_slice-a.ready").exists()
        assert (barrier_dir / "design_slice-b.ready").exists()
        return DesignDecision(action=DesignDecisionAction.APPROVE)

    scope = build_run_scope(repo_root)
    result = run_loop(
        scope,
        agent_cmd,
        on_design_interrupt=design_handler,
        on_build_interrupt=fail_on_build_interrupt,
        on_event=events.append,
    )

    assert result.status == RunStatus.COMPLETED
    assert interrupt_order == ["slice-a", "slice-b"]
    assert [r.slice_id for r in result.completed_slices] == ["slice-a", "slice-b"]
    assert read_git_ref(repo_root, "refs/heads/main") == main_head_before
    assert any("Dispatching parallel design batch (2 slices)" in msg for msg in events)
    assert any("Dispatching parallel build wave (2 slices)" in msg for msg in events)
    assert not any("RAW_STDOUT_" in msg or "RAW_STDERR_" in msg for msg in events)

    log_a = interrupt_log_paths["slice-a"].read_text(encoding="utf-8")
    log_b = interrupt_log_paths["slice-b"].read_text(encoding="utf-8")
    assert "RAW_STDOUT_design_slice-a" in log_a and "RAW_STDOUT_build_slice-a" in log_a
    assert "slice-b" not in log_a
    assert "RAW_STDOUT_design_slice-b" in log_b and "RAW_STDOUT_build_slice-b" in log_b
    assert "slice-a" not in log_b

    final_head = read_git_ref(repo_root, f"refs/heads/{result.run_branch}")
    final_state = json.loads(read_git_file(repo_root, final_head, ".cw/state.json"))
    assert final_state["slices"]["slice-a"]["status"] == "completed"
    assert final_state["slices"]["slice-b"]["status"] == "completed"


def test_runner_blast_radius_overlap_and_unknown_downgrade_to_serial_waves(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    init_git_repo(repo_root)
    write_slice(repo_root, "slice-a")
    write_slice(repo_root, "slice-b")
    write_slice(repo_root, "slice-c")
    write_slice(repo_root, "slice-d")
    commit_all(repo_root, "init")

    calls_log = tmp_path / "wave_calls.jsonl"
    agent_cmd = write_stub_agent(
        tmp_path / "wave_stub.py",
        f"""
import json, os
from pathlib import Path

phase = os.environ["CW_LOOP_PHASE"]
slice_id = os.environ["CW_LOOP_SLICE_ID"]
worktree = Path(os.environ["CW_LOOP_WORKTREE"])
slice_dir = worktree / ".cw" / "slices" / slice_id
slice_dir.mkdir(parents=True, exist_ok=True)
calls_log = Path({str(calls_log)!r})
with calls_log.open("a", encoding="utf-8") as handle:
    handle.write(json.dumps({{
        "phase": phase,
        "slice_id": slice_id,
        "has_shared_a": (worktree / "src" / "a_done.txt").is_file(),
    }}) + "\\n")

if phase == "design":
    if slice_id == "slice-a":
        br = "- 🟡 **Modified**\\n  - `src/shared.py` — edits `shared_fn`\\n"
    elif slice_id == "slice-b":
        br = "- 🟡 **Modified**\\n  - `src/shared.py` — edits `shared_fn`\\n"
    elif slice_id == "slice-c":
        br = "- 🟢 **Added**\\n  - `src/c_only.py` — isolated\\n"
    else:
        br = ""
    if br != "":
        content = f"# Design {{slice_id}}\\n\\n### Blast Radius\\n\\n{{br}}"
    else:
        content = f"# Design {{slice_id}}\\n\\nNo blast radius declared.\\n"
    (slice_dir / "design.md").write_text(content, encoding="utf-8")
elif phase == "build":
    (slice_dir / "build-design.md").write_text(f"# Build {{slice_id}}\\n", encoding="utf-8")
    (slice_dir / "trace.json").write_text(json.dumps({{"schemaVersion": 1, "slice": slice_id}}), encoding="utf-8")
    src_dir = worktree / "src"
    src_dir.mkdir(parents=True, exist_ok=True)
    if slice_id == "slice-a":
        (src_dir / "a_done.txt").write_text("from-a\\n", encoding="utf-8")
    (src_dir / f"{{slice_id.replace('-', '_')}}.py").write_text("OK = 1\\n", encoding="utf-8")
    state_path = worktree / ".cw" / "state.json"
    if state_path.exists():
        state = json.loads(state_path.read_text(encoding="utf-8"))
    else:
        state = {{"schema_version": 1, "slices": {{}}}}
    state.setdefault("slices", {{}})[slice_id] = {{"status": "completed"}}
    state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")
""",
    )

    events: list[str] = []
    scope = build_run_scope(repo_root)
    result = run_loop(
        scope,
        agent_cmd,
        on_design_interrupt=approve_all,
        on_build_interrupt=fail_on_build_interrupt,
        on_event=events.append,
    )

    assert result.status == RunStatus.COMPLETED
    assert [r.slice_id for r in result.completed_slices] == ["slice-a", "slice-b", "slice-c", "slice-d"]
    assert any("Blast Radius overlap detected: slice-a <-> slice-b (src/shared.py)" in msg for msg in events)
    assert any("Blast Radius unknown" in msg and "slice-d" in msg for msg in events)
    assert any("Dispatching parallel build wave (2 slices): slice-a, slice-c" in msg for msg in events)

    all_calls = [json.loads(line) for line in calls_log.read_text(encoding="utf-8").splitlines()]
    # Each slice is designed exactly once (downgraded wave-2 slice-b reuses approved design.md).
    design_slices = [c["slice_id"] for c in all_calls if c["phase"] == "design"]
    assert sorted(design_slices) == ["slice-a", "slice-b", "slice-c", "slice-d"]
    assert len(design_slices) == 4
    # slice-b built in wave 2 on top of slice-a's merged Run Branch!
    b_build = [c for c in all_calls if c["phase"] == "build" and c["slice_id"] == "slice-b"][0]
    assert b_build["has_shared_a"] is True


def test_runner_parallel_design_failure_and_batch_quit_abort_resume(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    init_git_repo(repo_root)
    write_slice(repo_root, "slice-a")
    write_slice(repo_root, "slice-b")
    commit_all(repo_root, "init")

    calls_log = tmp_path / "batch_design.jsonl"
    agent_cmd = write_stub_agent(
        tmp_path / "batch_design_stub.py",
        f"""
import json, os, sys
from pathlib import Path
phase = os.environ["CW_LOOP_PHASE"]
slice_id = os.environ["CW_LOOP_SLICE_ID"]
worktree = Path(os.environ["CW_LOOP_WORKTREE"])
slice_dir = worktree / ".cw" / "slices" / slice_id
slice_dir.mkdir(parents=True, exist_ok=True)
with Path({str(calls_log)!r}).open("a", encoding="utf-8") as handle:
    handle.write(json.dumps({{"phase": phase, "slice_id": slice_id}}) + "\\n")
if phase == "design":
    if slice_id == "slice-a" and not (Path({str(tmp_path)!r}) / "fix_a").exists():
        sys.stderr.write("design crash")
        sys.exit(1)
    (slice_dir / "design.md").write_text(f"# Design {{slice_id}}\\n\\n### Blast Radius\\n- `src/{{slice_id}}.py`\\n", encoding="utf-8")
elif phase == "build":
    (slice_dir / "build-design.md").write_text("# Build\\n", encoding="utf-8")
    (slice_dir / "trace.json").write_text("{{}}", encoding="utf-8")
    (worktree / f"{{slice_id}}.py").write_text("OK = 1\\n", encoding="utf-8")
    state_path = worktree / ".cw" / "state.json"
    state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {{"slices": {{}}}}
    state.setdefault("slices", {{}})[slice_id] = {{"status": "completed"}}
    state_path.write_text(json.dumps(state), encoding="utf-8")
""",
    )

    # 1. Partial design failure: slice-a fails, slice-b succeeds; approve slice-a after fixing, quit on slice-b.
    seen_design_interrupts: list[tuple[str, str | None]] = []

    def quit_on_b(ctx: DesignInterruptContext) -> DesignDecision:
        seen_design_interrupts.append((ctx.slice_id, ctx.last_error))
        if ctx.slice_id == "slice-a" and ctx.last_error is not None:
            (tmp_path / "fix_a").write_text("ok", encoding="utf-8")
            return DesignDecision(action=DesignDecisionAction.RETRY)
        if ctx.slice_id == "slice-a":
            return DesignDecision(action=DesignDecisionAction.APPROVE)
        return DesignDecision(action=DesignDecisionAction.QUIT)

    scope = build_run_scope(repo_root)
    paused = run_loop(scope, agent_cmd, quit_on_b, fail_on_build_interrupt)
    assert paused.status == RunStatus.PAUSED
    assert paused.paused_slice_id == "slice-b"
    assert seen_design_interrupts[0][0] == "slice-a"
    assert seen_design_interrupts[0][1] is not None
    assert seen_design_interrupts[1][0] == "slice-a"
    assert seen_design_interrupts[1][1] is None
    assert seen_design_interrupts[2][0] == "slice-b"

    # Resume approves only slice-b and builds both without re-designing either.
    calls_log.write_text("", encoding="utf-8")
    resumed_seen: list[str] = []

    def approve_remaining(ctx: DesignInterruptContext) -> DesignDecision:
        resumed_seen.append(ctx.slice_id)
        return DesignDecision(action=DesignDecisionAction.APPROVE)

    resumed = resume_run(repo_root, approve_remaining, fail_on_build_interrupt, run_id=paused.run_id)
    assert resumed.status == RunStatus.COMPLETED
    assert resumed_seen == ["slice-b"]
    resumed_calls = [json.loads(line) for line in calls_log.read_text(encoding="utf-8").splitlines()]
    assert not any(c["phase"] == "design" for c in resumed_calls)

    # 2. Abort during batch Design Interrupt cleans up ALL active worktrees (including approved slice-a).
    def abort_on_b(ctx: DesignInterruptContext) -> DesignDecision:
        if ctx.slice_id == "slice-a":
            return DesignDecision(action=DesignDecisionAction.APPROVE)
        return DesignDecision(action=DesignDecisionAction.ABORT)

    aborted = run_loop(scope, agent_cmd, abort_on_b, fail_on_build_interrupt)
    assert aborted.status == RunStatus.ABORTED
    worktree_list = subprocess.check_output(
        ["git", "-C", str(repo_root), "worktree", "list", "--porcelain"],
        text=True,
    )
    assert worktree_list.count("worktree ") == 1


def test_runner_parallel_build_wave_partial_failure_defer_and_abort_cleanup(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    init_git_repo(repo_root)
    write_slice(repo_root, "slice-a")
    write_slice(repo_root, "slice-b")
    write_slice(repo_root, "slice-c", blocked_by="slice-a")
    write_slice(repo_root, "slice-d")
    commit_all(repo_root, "init")

    agent_cmd = write_stub_agent(
        tmp_path / "wave_fail_stub.py",
        """
import json, os, sys
from pathlib import Path
phase = os.environ["CW_LOOP_PHASE"]
slice_id = os.environ["CW_LOOP_SLICE_ID"]
worktree = Path(os.environ["CW_LOOP_WORKTREE"])
slice_dir = worktree / ".cw" / "slices" / slice_id
slice_dir.mkdir(parents=True, exist_ok=True)
if phase == "design":
    if slice_id in {"slice-a", "slice-b"}:
        br = f"- `src/{slice_id}.py`\\n"
    elif slice_id == "slice-d":
        br = "- `src/slice-a.py`\\n"
    else:
        br = "- `src/slice-c.py`\\n"
    (slice_dir / "design.md").write_text(f"# Design {slice_id}\\n\\n### Blast Radius\\n{br}", encoding="utf-8")
elif phase == "build":
    if slice_id == "slice-b":
        sys.stderr.write("b build failed")
        sys.exit(2)
    (slice_dir / "build-design.md").write_text("# Build\\n", encoding="utf-8")
    (slice_dir / "trace.json").write_text("{}", encoding="utf-8")
    (worktree / f"{slice_id}.py").write_text("OK = 1\\n", encoding="utf-8")
    state_path = worktree / ".cw" / "state.json"
    state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {"slices": {}}
    state.setdefault("slices", {})[slice_id] = {"status": "completed"}
    state_path.write_text(json.dumps(state), encoding="utf-8")
""",
    )

    # Wave 1: (slice-a, slice-b) -> a succeeds, b fails; Wave 2: (slice-d,) overlaps slice-a.
    # Choosing ABORT at slice-b's Build Failure Interrupt short-circuits wave 2 and cleans up slice-d's worktree!
    scope = build_run_scope(repo_root)
    aborted = run_loop(
        scope,
        agent_cmd,
        on_design_interrupt=approve_all,
        on_build_interrupt=lambda _ctx: BuildDecision(action=BuildDecisionAction.ABORT),
    )
    assert aborted.status == RunStatus.ABORTED
    assert [r.slice_id for r in aborted.completed_slices] == ["slice-a"]
    worktree_list = subprocess.check_output(
        ["git", "-C", str(repo_root), "worktree", "list", "--porcelain"],
        text=True,
    )
    assert worktree_list.count("worktree ") == 1

    # Choosing DEFER at slice-b lets wave 2 (slice-d) and unblocked slice-c finish cleanly, then pauses.
    deferred = run_loop(
        scope,
        agent_cmd,
        on_design_interrupt=approve_all,
        on_build_interrupt=lambda _ctx: BuildDecision(action=BuildDecisionAction.DEFER),
    )
    assert deferred.status == RunStatus.PAUSED
    assert [r.slice_id for r in deferred.completed_slices] == ["slice-a", "slice-c", "slice-d"]
    assert deferred.failed_slices == ("slice-b",)


def test_runner_resume_multiple_design_approved_and_building_slices(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    init_git_repo(repo_root)
    write_slice(repo_root, "slice-a")
    write_slice(repo_root, "slice-b")
    commit_all(repo_root, "init")

    calls_log = tmp_path / "multi_resume.jsonl"
    agent_cmd = write_stub_agent(
        tmp_path / "multi_resume_stub.py",
        f"""
import json, os, sys
from pathlib import Path
phase = os.environ["CW_LOOP_PHASE"]
slice_id = os.environ["CW_LOOP_SLICE_ID"]
worktree = Path(os.environ["CW_LOOP_WORKTREE"])
slice_dir = worktree / ".cw" / "slices" / slice_id
slice_dir.mkdir(parents=True, exist_ok=True)
with Path({str(calls_log)!r}).open("a", encoding="utf-8") as handle:
    handle.write(json.dumps({{"phase": phase, "slice_id": slice_id, "failure_summary": os.environ.get("CW_LOOP_FAILURE_SUMMARY")}}) + "\\n")
if phase == "build":
    if slice_id == "slice-b":
        sys.stderr.write("still broken")
        sys.exit(1)
    (slice_dir / "build-design.md").write_text("# Build\\n", encoding="utf-8")
    (slice_dir / "trace.json").write_text("{{}}", encoding="utf-8")
    (worktree / f"{{slice_id}}.py").write_text("OK = 1\\n", encoding="utf-8")
    state_path = worktree / ".cw" / "state.json"
    state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {{"slices": {{}}}}
    state.setdefault("slices", {{}})[slice_id] = {{"status": "completed"}}
    state_path.write_text(json.dumps(state), encoding="utf-8")
""",
    )

    run_id = "20261229-101500-multi1"
    run_branch = create_run_branch(repo_root, run_id)
    base_sha = resolve_branch_commit(repo_root, run_branch)
    queued = (
        PlannedSlice(slice_id="slice-a", blocked_by=(), classification=SliceClassification.PENDING),
        PlannedSlice(slice_id="slice-b", blocked_by=(), classification=SliceClassification.PENDING),
    )
    create_run_checkpoint(repo_root, run_id, run_branch, agent_cmd, queued)
    save_slice_checkpoint(
        repo_root,
        run_id,
        SliceState(
            slice_id="slice-a",
            order_index=0,
            blocked_by=(),
            status=SliceStatus.DESIGN_APPROVED,
            design_attempts=1,
            build_attempts=0,
            worktree_path=None,
            slice_branch=None,
            base_commit=base_sha,
            merged_commit=None,
            design_snapshot="# Design A\n\n### Blast Radius\n- `src/a.py`\n",
            last_feedback=None,
            error_code=None,
            error_message=None,
        ),
    )
    save_slice_checkpoint(
        repo_root,
        run_id,
        SliceState(
            slice_id="slice-b",
            order_index=1,
            blocked_by=(),
            status=SliceStatus.BUILDING,
            design_attempts=1,
            build_attempts=2,
            worktree_path=None,
            slice_branch=None,
            base_commit=base_sha,
            merged_commit=None,
            design_snapshot="# Design B\n\n### Blast Radius\n- `src/b.py`\n",
            last_feedback=None,
            error_code="AGENT_EXECUTION_FAILED",
            error_message="prior crash",
        ),
    )

    seen_interrupts: list[BuildInterruptContext] = []

    def capture(ctx: BuildInterruptContext) -> BuildDecision:
        seen_interrupts.append(ctx)
        return BuildDecision(action=BuildDecisionAction.QUIT)

    resumed = resume_run(repo_root, approve_all, capture, run_id=run_id)
    assert resumed.status == RunStatus.PAUSED
    assert [r.slice_id for r in resumed.completed_slices] == ["slice-a"]
    assert len(seen_interrupts) == 1
    assert seen_interrupts[0].slice_id == "slice-b"
    assert seen_interrupts[0].build_attempts == 2
    assert seen_interrupts[0].log_path is not None

    calls = [json.loads(line) for line in calls_log.read_text(encoding="utf-8").splitlines()]
    assert not any(c["phase"] == "design" for c in calls)
    b_call = [c for c in calls if c["slice_id"] == "slice-b"][0]
    assert b_call["failure_summary"] is not None and "prior crash" in b_call["failure_summary"]


def test_verify_no_conflict_markers_checks_text_files_and_skips_deleted_or_binary(tmp_path: Path) -> None:
    clean_file = tmp_path / "clean.py"
    clean_file.write_text("VALUE = 1\n", encoding="utf-8")
    binary_file = tmp_path / "blob.bin"
    binary_file.write_bytes(b"\xff\xfe\x00<<<<<<<")
    verify_no_conflict_markers(tmp_path, ("clean.py", "deleted.py", "blob.bin"))

    for marker_line in ("<<<<<<< HEAD", "=======", ">>>>>>> other"):
        marked_file = tmp_path / "marked.py"
        marked_file.write_text(f"a = 1\n{marker_line}\nb = 2\n", encoding="utf-8")
        with pytest.raises(GitOperationError) as marker_err:
            verify_no_conflict_markers(tmp_path, ("marked.py",))
        assert marker_err.value.code == "MERGE_CONFLICT_UNRESOLVED"


def test_collect_reverification_test_commands_dedups_and_fails_closed(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    init_git_repo(repo_root)
    (repo_root / ".cw").mkdir(parents=True, exist_ok=True)
    (repo_root / ".cw" / "state.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "slices": {
                    "slice-a": {"status": "completed", "build": {"test_commands": ["pytest -q a", "pytest -q shared"]}},
                    "slice-c": {"status": "completed"},
                },
            }
        ),
        encoding="utf-8",
    )
    upstream_sha = commit_all(repo_root, "upstream")

    (repo_root / ".cw" / "state.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "slices": {
                    "slice-b": {"status": "completed", "build": {"test_commands": ["pytest -q b", "pytest -q shared"]}},
                },
            }
        ),
        encoding="utf-8",
    )
    slice_sha = commit_all(repo_root, "slice-b")

    commands = collect_reverification_test_commands(
        repo_root=repo_root,
        slice_head_sha=slice_sha,
        slice_id="slice-b",
        current_run_head=upstream_sha,
        incoming_slice_ids=("slice-a", "slice-c"),
    )
    assert commands == ("pytest -q b", "pytest -q shared", "pytest -q a")

    (repo_root / ".cw" / "state.json").write_text(
        json.dumps({"schema_version": 1, "slices": {"slice-missing": {"status": "completed"}}}),
        encoding="utf-8",
    )
    missing_sha = commit_all(repo_root, "missing")
    with pytest.raises(AgentContractError) as missing_err:
        collect_reverification_test_commands(
            repo_root=repo_root,
            slice_head_sha=missing_sha,
            slice_id="slice-missing",
            current_run_head=upstream_sha,
            incoming_slice_ids=(),
        )
    assert missing_err.value.code == "MERGE_REVERIFY_FAILED"

    (repo_root / ".cw" / "state.json").write_text(
        json.dumps({"schema_version": 1, "slices": {"slice-empty": {"status": "completed", "build": {"test_commands": []}}}}),
        encoding="utf-8",
    )
    empty_sha = commit_all(repo_root, "empty")
    with pytest.raises(AgentContractError) as empty_err:
        collect_reverification_test_commands(
            repo_root=repo_root,
            slice_head_sha=empty_sha,
            slice_id="slice-empty",
            current_run_head=upstream_sha,
            incoming_slice_ids=(),
        )
    assert empty_err.value.code == "MERGE_REVERIFY_FAILED"


def test_run_slice_verification_tests_logs_output_and_raises_on_failure(tmp_path: Path) -> None:
    log_path = tmp_path / "logs" / "slice-b.log"
    run_slice_verification_tests(
        worktree_path=tmp_path,
        slice_id="slice-b",
        test_commands=(f'{sys.executable} -c "print(\'REVERIFY_OK\')"',),
        log_path=log_path,
    )
    assert "REVERIFY_OK" in log_path.read_text(encoding="utf-8")

    with pytest.raises(AgentContractError) as fail_err:
        run_slice_verification_tests(
            worktree_path=tmp_path,
            slice_id="slice-b",
            test_commands=(f'{sys.executable} -c "import sys; sys.stderr.write(\'BOOM\\n\'); sys.exit(3)"',),
            log_path=log_path,
        )
    assert fail_err.value.code == "MERGE_REVERIFY_FAILED"
    assert "BOOM" in fail_err.value.message
    assert "exit_code=3" in log_path.read_text(encoding="utf-8")


def test_git_ops_code_conflict_resolution_premerges_state_and_commits_before_reverify(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    init_git_repo(repo_root)
    (repo_root / "shared.py").write_text("VALUE = 0\n", encoding="utf-8")
    (repo_root / ".cw").mkdir(parents=True, exist_ok=True)
    (repo_root / ".cw" / "state.json").write_text(json.dumps({"schema_version": 1, "slices": {}}, indent=2) + "\n", encoding="utf-8")
    write_slice(repo_root, "slice-a")
    write_slice(repo_root, "slice-b")
    commit_all(repo_root, "init")

    run_id = "20261229-110000-auto01"
    run_branch = create_run_branch(repo_root, run_id)
    wt_a = create_slice_worktree(repo_root, run_id, run_branch, "slice-a")
    wt_b = create_slice_worktree(repo_root, run_id, run_branch, "slice-b")
    required_a = (
        ".cw/slices/slice-a/design.md",
        ".cw/slices/slice-a/build-design.md",
        ".cw/slices/slice-a/trace.json",
        ".cw/state.json",
    )
    required_b = (
        ".cw/slices/slice-b/design.md",
        ".cw/slices/slice-b/build-design.md",
        ".cw/slices/slice-b/trace.json",
        ".cw/state.json",
    )
    try:
        write_valid_cw_artifacts(wt_a.worktree_path, "slice-a")
        (wt_a.worktree_path / ".cw" / "slices" / "slice-a" / "design.md").write_text("# Design A\n\nAdds 10.\n", encoding="utf-8")
        (wt_a.worktree_path / ".cw" / "slices" / "slice-a" / "build-design.md").write_text("# Build A\n\nImplemented +10.\n", encoding="utf-8")
        (wt_a.worktree_path / "shared.py").write_text("VALUE = 10\n", encoding="utf-8")
        merged_a = commit_and_merge_slice(repo_root, run_branch, wt_a, required_a).merged_commit

        write_valid_cw_artifacts(wt_b.worktree_path, "slice-b")
        (wt_b.worktree_path / "shared.py").write_text("VALUE = 20\n", encoding="utf-8")

        captured_contexts: list[MergeConflictContext] = []
        observed_commit_order: list[str] = []

        def resolve_ok(ctx: MergeConflictContext) -> None:
            captured_contexts.append(ctx)
            (ctx.worktree_path / "shared.py").write_text("VALUE = 30\n", encoding="utf-8")

        def reverify_and_drop_temp(ctx: MergeConflictContext, final_head_sha: str) -> None:
            status_out = subprocess.check_output(
                ["git", "-C", str(ctx.worktree_path), "status", "--porcelain"],
                text=True,
            ).strip()
            assert status_out == ""
            assert read_git_ref(repo_root, f"refs/heads/{run_branch}") == merged_a
            assert read_git_file(repo_root, final_head_sha, "shared.py") == "VALUE = 30\n"
            # Simulate a test run leaving an untracked temp file; it must NOT be committed.
            (ctx.worktree_path / "pytest-temp-artifact.tmp").write_text("cache", encoding="utf-8")
            observed_commit_order.append(final_head_sha)

        outcome = commit_and_merge_slice(
            repo_root,
            run_branch,
            wt_b,
            required_b,
            on_conflict_resolve=resolve_ok,
            on_conflict_reverify=reverify_and_drop_temp,
        )
        assert outcome.conflict_merged is True
        assert outcome.conflicted_files == ("shared.py",)
        assert outcome.merged_commit == observed_commit_order[0]
        assert len(captured_contexts) == 1
        assert captured_contexts[0].conflicted_files == ("shared.py",)
        assert [inc.slice_id for inc in captured_contexts[0].incoming_slices] == ["slice-a"]
        assert "Adds 10." in captured_contexts[0].incoming_slices[0].design_markdown
        assert "Implemented +10." in captured_contexts[0].incoming_slices[0].build_design_markdown
        tree_paths = list_tree_paths(repo_root, outcome.merged_commit)
        assert "pytest-temp-artifact.tmp" not in tree_paths
        merged_state = json.loads(read_git_file(repo_root, outcome.merged_commit, ".cw/state.json"))
        assert merged_state["slices"]["slice-a"]["status"] == "completed"
        assert merged_state["slices"]["slice-b"]["status"] == "completed"
    finally:
        cleanup_slice_worktree(repo_root, wt_a)
        cleanup_slice_worktree(repo_root, wt_b)


def test_git_ops_code_conflict_edge_cases_and_clean_rollback(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    init_git_repo(repo_root)
    (repo_root / "shared.py").write_text("VALUE = 0\n", encoding="utf-8")
    (repo_root / ".cw").mkdir(parents=True, exist_ok=True)
    (repo_root / ".cw" / "state.json").write_text(json.dumps({"schema_version": 1, "slices": {}}, indent=2) + "\n", encoding="utf-8")
    write_slice(repo_root, "slice-a")
    write_slice(repo_root, "slice-b")
    commit_all(repo_root, "init")

    run_id = "20261229-110500-rb01"
    run_branch = create_run_branch(repo_root, run_id)
    wt_a = create_slice_worktree(repo_root, run_id, run_branch, "slice-a")
    wt_b = create_slice_worktree(repo_root, run_id, run_branch, "slice-b")
    required_a = (
        ".cw/slices/slice-a/design.md",
        ".cw/slices/slice-a/build-design.md",
        ".cw/slices/slice-a/trace.json",
        ".cw/state.json",
    )
    required_b = (
        ".cw/slices/slice-b/design.md",
        ".cw/slices/slice-b/build-design.md",
        ".cw/slices/slice-b/trace.json",
        ".cw/state.json",
    )
    try:
        write_valid_cw_artifacts(wt_a.worktree_path, "slice-a")
        (wt_a.worktree_path / "shared.py").write_text("VALUE = 1\n", encoding="utf-8")
        merged_a = commit_and_merge_slice(repo_root, run_branch, wt_a, required_a).merged_commit

        write_valid_cw_artifacts(wt_b.worktree_path, "slice-b")
        (wt_b.worktree_path / "shared.py").write_text("VALUE = 2\n", encoding="utf-8")
        slice_b_sha = commit_all(wt_b.worktree_path, "slice-b initial")

        # 1. Leftover conflict marker -> rollback
        def leave_marker(ctx: MergeConflictContext) -> None:
            (ctx.worktree_path / "shared.py").write_text("<<<<<<< HEAD\nVALUE = 2\n=======\nVALUE = 1\n>>>>>>> other\n", encoding="utf-8")

        with pytest.raises(GitOperationError) as marker_err:
            commit_and_merge_slice(repo_root, run_branch, wt_b, required_b, on_conflict_resolve=leave_marker)
        assert marker_err.value.code == "MERGE_CONFLICT_UNRESOLVED"
        assert read_git_ref(repo_root, f"refs/heads/{run_branch}") == merged_a
        assert read_git_ref(wt_b.worktree_path, "HEAD") == slice_b_sha

        # 2. Agent runs git merge --abort and returns 0 -> rollback
        def abort_merge(ctx: MergeConflictContext) -> None:
            subprocess.run(["git", "-C", str(ctx.worktree_path), "merge", "--abort"], check=True)

        with pytest.raises(GitOperationError) as abort_err:
            commit_and_merge_slice(repo_root, run_branch, wt_b, required_b, on_conflict_resolve=abort_merge)
        assert abort_err.value.code == "MERGE_CONFLICT_FAILED"
        assert read_git_ref(repo_root, f"refs/heads/{run_branch}") == merged_a
        assert read_git_ref(wt_b.worktree_path, "HEAD") == slice_b_sha

        # 3. Agent self-commits then leaves dirty working tree change -> rollback
        def self_commit_dirty(ctx: MergeConflictContext) -> None:
            (ctx.worktree_path / "shared.py").write_text("VALUE = 3\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(ctx.worktree_path), "add", "shared.py"], check=True)
            subprocess.run(["git", "-C", str(ctx.worktree_path), "commit", "--no-edit"], check=True, capture_output=True)
            (ctx.worktree_path / "shared.py").write_text("VALUE = 4\n", encoding="utf-8")

        with pytest.raises(GitOperationError) as dirty_err:
            commit_and_merge_slice(repo_root, run_branch, wt_b, required_b, on_conflict_resolve=self_commit_dirty)
        assert dirty_err.value.code == "MERGE_CONFLICT_UNRESOLVED"
        assert read_git_ref(repo_root, f"refs/heads/{run_branch}") == merged_a
        assert read_git_ref(wt_b.worktree_path, "HEAD") == slice_b_sha

        # 4. Agent drops upstream slice entry from .cw/state.json -> rollback
        def drop_upstream_state(ctx: MergeConflictContext) -> None:
            (ctx.worktree_path / "shared.py").write_text("VALUE = 3\n", encoding="utf-8")
            state_path = ctx.worktree_path / ".cw" / "state.json"
            state_path.write_text(json.dumps({"schema_version": 1, "slices": {"slice-b": {"status": "completed"}}}), encoding="utf-8")

        with pytest.raises(GitOperationError) as state_err:
            commit_and_merge_slice(repo_root, run_branch, wt_b, required_b, on_conflict_resolve=drop_upstream_state)
        assert state_err.value.code == "MERGE_CONFLICT_FAILED"
        assert read_git_ref(repo_root, f"refs/heads/{run_branch}") == merged_a
        assert read_git_ref(wt_b.worktree_path, "HEAD") == slice_b_sha

        # 5. Re-verification fails after local merge commit -> hard reset back to slice_b_sha
        def resolve_clean(ctx: MergeConflictContext) -> None:
            (ctx.worktree_path / "shared.py").write_text("VALUE = 3\n", encoding="utf-8")

        def fail_reverify(_ctx: MergeConflictContext, _final_sha: str) -> None:
            raise AgentContractError("MERGE_REVERIFY_FAILED", "tests failed")

        with pytest.raises(AgentContractError) as rev_err:
            commit_and_merge_slice(
                repo_root,
                run_branch,
                wt_b,
                required_b,
                on_conflict_resolve=resolve_clean,
                on_conflict_reverify=fail_reverify,
            )
        assert rev_err.value.code == "MERGE_REVERIFY_FAILED"
        assert read_git_ref(repo_root, f"refs/heads/{run_branch}") == merged_a
        assert read_git_ref(wt_b.worktree_path, "HEAD") == slice_b_sha

        # 6. Agent self-commits cleanly -> accepted and marked conflict_merged=True
        def self_commit_clean(ctx: MergeConflictContext) -> None:
            (ctx.worktree_path / "shared.py").write_text("VALUE = 5\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(ctx.worktree_path), "add", "shared.py"], check=True)
            subprocess.run(["git", "-C", str(ctx.worktree_path), "commit", "--no-edit"], check=True, capture_output=True)

        accepted = commit_and_merge_slice(repo_root, run_branch, wt_b, required_b, on_conflict_resolve=self_commit_clean)
        assert accepted.conflict_merged is True
        assert read_git_ref(repo_root, f"refs/heads/{run_branch}") == accepted.merged_commit
    finally:
        cleanup_slice_worktree(repo_root, wt_a)
        cleanup_slice_worktree(repo_root, wt_b)


def test_runner_auto_resolves_real_merge_conflict_runs_both_tests_and_persists_flag(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    init_git_repo(repo_root)
    (repo_root / "shared.py").write_text("VALUE = 0\n", encoding="utf-8")
    (repo_root / ".cw").mkdir(parents=True, exist_ok=True)
    (repo_root / ".cw" / "state.json").write_text(json.dumps({"schema_version": 1, "slices": {}}, indent=2) + "\n", encoding="utf-8")
    write_slice(repo_root, "slice-a")
    write_slice(repo_root, "slice-b")
    commit_all(repo_root, "init")

    prompt_log = tmp_path / "conflict_prompts.jsonl"
    test_log = tmp_path / "reverify_tests.log"
    agent_cmd = write_stub_agent(
        tmp_path / "conflict_agent.py",
        f"""
import json, os, sys
from pathlib import Path

phase = os.environ["CW_LOOP_PHASE"]
slice_id = os.environ["CW_LOOP_SLICE_ID"]
worktree = Path(os.environ["CW_LOOP_WORKTREE"])
slice_dir = worktree / ".cw" / "slices" / slice_id
slice_dir.mkdir(parents=True, exist_ok=True)
stdin_text = sys.stdin.read()

if phase == "design":
    declared_file = "declared_a.py" if slice_id == "slice-a" else "declared_b.py"
    (slice_dir / "design.md").write_text(
        f"# Design {{slice_id}}\\n\\nChanges behavior for {{slice_id}}.\\n\\n### Blast Radius\\n- `{{declared_file}}`\\n",
        encoding="utf-8",
    )
elif phase == "build":
    (slice_dir / "build-design.md").write_text(
        f"# Build {{slice_id}}\\n\\nDelivered implementation for {{slice_id}}.\\n",
        encoding="utf-8",
    )
    (slice_dir / "trace.json").write_text(json.dumps({{"schemaVersion": 1, "slice": slice_id}}), encoding="utf-8")
    value = "1" if slice_id == "slice-a" else "2"
    (worktree / "shared.py").write_text(f"VALUE = {{value}}\\n", encoding="utf-8")
    test_script = f"import pathlib; pathlib.Path({str(test_log)!r}).open('a').write('{{slice_id}}' + chr(10))"
    test_cmd = f"{{sys.executable}} -c \\"{{test_script}}\\""
    state_path = worktree / ".cw" / "state.json"
    state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {{"schema_version": 1, "slices": {{}}}}
    state.setdefault("slices", {{}})[slice_id] = {{
        "status": "completed",
        "build": {{"test_commands": [test_cmd]}},
    }}
    state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")
elif phase == "merge_conflict":
    with open({str(prompt_log)!r}, "a", encoding="utf-8") as handle:
        handle.write(json.dumps({{
            "slice_id": slice_id,
            "conflict_files": os.environ.get("CW_LOOP_CONFLICT_FILES"),
            "incoming_slices": os.environ.get("CW_LOOP_INCOMING_SLICES"),
            "stdin": stdin_text,
        }}) + "\\n")
    (worktree / "shared.py").write_text("VALUE = 12\\n", encoding="utf-8")
""",
    )

    events: list[str] = []
    scope = build_run_scope(repo_root)
    result = run_loop(scope, agent_cmd, approve_all, fail_on_build_interrupt, on_event=events.append)
    assert result.status == RunStatus.COMPLETED
    assert len(result.completed_slices) == 2

    prompt_records = [json.loads(line) for line in prompt_log.read_text(encoding="utf-8").splitlines()]
    assert len(prompt_records) == 1
    rec = prompt_records[0]
    assert rec["conflict_files"] == "shared.py"
    other_id = "slice-a" if rec["slice_id"] == "slice-b" else "slice-b"
    assert rec["incoming_slices"] == other_id
    assert f"Changes behavior for {rec['slice_id']}" in rec["stdin"]
    assert f"Delivered implementation for {rec['slice_id']}" in rec["stdin"]
    assert f"Changes behavior for {other_id}" in rec["stdin"]
    assert f"Delivered implementation for {other_id}" in rec["stdin"]

    # Current slice test runs first, then conflicting upstream slice test runs second.
    executed_tests = test_log.read_text(encoding="utf-8").splitlines()
    assert executed_tests == [rec["slice_id"], other_id]

    assert any("merge conflict detected (shared.py)" in event for event in events)
    assert any("conflict resolved & re-verified" in event for event in events)

    from cw_loop.checkpoint import resolve_checkpoint_db_path

    connection = sqlite3.connect(str(resolve_checkpoint_db_path(repo_root)))
    try:
        rows = connection.execute(
            "SELECT slice_id, conflict_merged FROM slice_states WHERE run_id = ?",
            (result.run_id,),
        ).fetchall()
    finally:
        connection.close()
    flags = {str(slice_id): bool(int(flag)) for slice_id, flag in rows}
    assert flags[rec["slice_id"]] is True
    assert flags[other_id] is False


def test_runner_conflict_failure_rolls_back_escalates_without_autoretry_and_retry_succeeds(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    init_git_repo(repo_root)
    (repo_root / "shared.py").write_text("VALUE = 0\n", encoding="utf-8")
    (repo_root / ".cw").mkdir(parents=True, exist_ok=True)
    (repo_root / ".cw" / "state.json").write_text(json.dumps({"schema_version": 1, "slices": {}}, indent=2) + "\n", encoding="utf-8")
    write_slice(repo_root, "slice-a")
    write_slice(repo_root, "slice-b")
    commit_all(repo_root, "init")

    calls_log = tmp_path / "calls.jsonl"
    agent_cmd = write_stub_agent(
        tmp_path / "conflict_fail_agent.py",
        f"""
import json, os, sys
from pathlib import Path

phase = os.environ["CW_LOOP_PHASE"]
slice_id = os.environ["CW_LOOP_SLICE_ID"]
worktree = Path(os.environ["CW_LOOP_WORKTREE"])
slice_dir = worktree / ".cw" / "slices" / slice_id
slice_dir.mkdir(parents=True, exist_ok=True)

with open({str(calls_log)!r}, "a", encoding="utf-8") as handle:
    handle.write(json.dumps({{"phase": phase, "slice_id": slice_id, "failure": os.environ.get("CW_LOOP_FAILURE_SUMMARY")}}) + "\\n")

if phase == "design":
    declared = "only_a.py" if slice_id == "slice-a" else "only_b.py"
    (slice_dir / "design.md").write_text(f"# Design {{slice_id}}\\n\\n### Blast Radius\\n- `{{declared}}`\\n", encoding="utf-8")
elif phase == "build":
    (slice_dir / "build-design.md").write_text(f"# Build {{slice_id}}\\n", encoding="utf-8")
    (slice_dir / "trace.json").write_text(json.dumps({{"schemaVersion": 1, "slice": slice_id}}), encoding="utf-8")
    failure_summary = os.environ.get("CW_LOOP_FAILURE_SUMMARY") or ""
    if slice_id == "slice-a":
        (worktree / "shared.py").write_text("VALUE = 1\\n", encoding="utf-8")
        test_cmd = f"{{sys.executable}} -c \\"import sys; content = open('shared.py').read(); sys.exit(0 if 'KEEP_A' in content or 'VALUE = 1' in content else 1)\\""
    else:
        if "MERGE_REVERIFY_FAILED" in failure_summary:
            (worktree / "shared.py").write_text("VALUE = 1\\nKEEP_A = True\\n", encoding="utf-8")
        else:
            (worktree / "shared.py").write_text("VALUE = 2\\n", encoding="utf-8")
        test_cmd = f"{{sys.executable}} -c \\"import sys; sys.exit(0)\\""
    state_path = worktree / ".cw" / "state.json"
    state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {{"schema_version": 1, "slices": {{}}}}
    state.setdefault("slices", {{}})[slice_id] = {{
        "status": "completed",
        "build": {{"test_commands": [test_cmd]}},
    }}
    state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")
elif phase == "merge_conflict":
    # Intentionally break slice-a's assertion during conflict resolution -> upstream regression caught!
    (worktree / "shared.py").write_text("VALUE = 999\\n", encoding="utf-8")
""",
    )

    seen_interrupts: list[BuildInterruptContext] = []

    def retry_once(ctx: BuildInterruptContext) -> BuildDecision:
        seen_interrupts.append(ctx)
        return BuildDecision(action=BuildDecisionAction.RETRY)

    scope = build_run_scope(repo_root)
    result = run_loop(scope, agent_cmd, approve_all, retry_once)
    assert result.status == RunStatus.COMPLETED
    assert len(seen_interrupts) == 1
    assert "MERGE_REVERIFY_FAILED" in seen_interrupts[0].failure_summary
    # Conflict failure must NOT consume automatic build retry before escalating.
    assert seen_interrupts[0].build_attempts == 1

    calls = [json.loads(line) for line in calls_log.read_text(encoding="utf-8").splitlines()]
    conflicted_id = seen_interrupts[0].slice_id
    build_calls_for_conflicted = [c for c in calls if c["slice_id"] == conflicted_id and c["phase"] == "build"]
    conflict_calls_for_conflicted = [c for c in calls if c["slice_id"] == conflicted_id and c["phase"] == "merge_conflict"]
    assert len(conflict_calls_for_conflicted) == 1
    assert len(build_calls_for_conflicted) == 2
    assert "MERGE_REVERIFY_FAILED" in (build_calls_for_conflicted[1]["failure"] or "")

    from cw_loop.checkpoint import resolve_checkpoint_db_path

    connection = sqlite3.connect(str(resolve_checkpoint_db_path(repo_root)))
    try:
        rows = connection.execute(
            "SELECT slice_id, conflict_merged FROM slice_states WHERE run_id = ?",
            (result.run_id,),
        ).fetchall()
    finally:
        connection.close()
    assert all(int(flag) == 0 for _slice_id, flag in rows)
