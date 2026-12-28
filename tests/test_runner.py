from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from cw_loop.agent import (
    AgentContractError,
    AgentInvocation,
    AgentPhase,
    extract_design_summary,
    resolve_agent_command,
    run_headless_agent,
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
    cleanup_slice_worktree,
    commit_and_merge_slice,
    create_run_branch,
    create_slice_worktree,
    resolve_branch_commit,
)
from cw_loop.runner import (
    DesignDecision,
    DesignDecisionAction,
    DesignInterruptContext,
    resume_run,
    run_serial_loop,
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
        merged_sha = commit_and_merge_slice(repo_root, run_branch, worktree, required_paths)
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
        merged_sha = commit_and_merge_slice(repo_root, run_branch, worktree, required_paths)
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
    result = run_serial_loop(scope, agent_cmd, on_design_interrupt=handler)

    assert result.status == RunStatus.COMPLETED
    assert result.error_code is None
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
    result = run_serial_loop(scope, agent_cmd, on_design_interrupt=handler)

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
    skip_result = run_serial_loop(scope, agent_cmd, on_design_interrupt=skip_first_handler, on_event=events.append)

    assert skip_result.status == RunStatus.COMPLETED
    assert skip_result.skipped_slices == ("slice-01",)
    assert [r.slice_id for r in skip_result.completed_slices] == ["slice-02"]
    assert any("slice-02" in msg and "slice-01" in msg for msg in events)

    def abort_second_handler(context: DesignInterruptContext) -> DesignDecision:
        if context.slice_id == "slice-01":
            return DesignDecision(action=DesignDecisionAction.APPROVE)
        return DesignDecision(action=DesignDecisionAction.ABORT)

    abort_result = run_serial_loop(scope, agent_cmd, on_design_interrupt=abort_second_handler)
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
    result = run_serial_loop(scope, agent_cmd, on_design_interrupt=handler)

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
    first_result = run_serial_loop(scope, agent_cmd, on_design_interrupt=quit_on_second)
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
        run_id=run_id_designing,
    )
    assert resumed_designing.status == RunStatus.COMPLETED
    assert interrupt_called["count"] == 1
    calls_designing = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    assert [(c["slice_id"], c["phase"]) for c in calls_designing] == [("slice-01", "design"), ("slice-01", "build")]
    with pytest.raises(CheckpointError) as done_err:
        load_run_checkpoint(repo_root, run_id_designing)
    assert done_err.value.code == "RUN_NOT_RESUMABLE"
