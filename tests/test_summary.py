from __future__ import annotations

import json
import subprocess
from pathlib import Path

from cw_loop.checkpoint import RunState, RunStatus, SliceState, SliceStatus
from cw_loop.summary import (
    build_run_summary,
    format_run_list,
    format_run_status,
    format_run_summary,
    has_substantive_structural_delta,
    inspect_run_status,
    parse_trace_signals,
)


def init_git_repo(repo_root: Path) -> None:
    subprocess.run(["git", "init", "-b", "main", str(repo_root)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo_root), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo_root), "config", "user.name", "Test User"], check=True)
    (repo_root / "README.md").write_text("# Demo\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo_root), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo_root), "commit", "-m", "init"], check=True, capture_output=True)


def commit_all(repo_root: Path, message: str) -> str:
    subprocess.run(["git", "-C", str(repo_root), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo_root), "commit", "-m", message], check=True, capture_output=True)
    return subprocess.check_output(
        ["git", "-C", str(repo_root), "rev-parse", "HEAD"],
        text=True,
    ).strip()


def make_slice_state(
    slice_id: str,
    order_index: int,
    status: SliceStatus,
    blocked_by: tuple[str, ...] = (),
    merged_commit: str | None = None,
    conflict_merged: bool = False,
    error_code: str | None = None,
    error_message: str | None = None,
    worktree_path: str | None = None,
    log_path: str | None = None,
) -> SliceState:
    return SliceState(
        slice_id=slice_id,
        order_index=order_index,
        blocked_by=blocked_by,
        status=status,
        design_attempts=1,
        build_attempts=1,
        worktree_path=worktree_path,
        slice_branch=None,
        base_commit=None,
        merged_commit=merged_commit,
        design_snapshot=None,
        last_feedback=None,
        error_code=error_code,
        error_message=error_message,
        log_path=log_path or f"/tmp/logs/{slice_id}.log",
        conflict_merged=conflict_merged,
    )


def test_parse_trace_signals_hotspots_top3_and_build_deltas() -> None:
    trace_doc = {
        "schemaVersion": 1,
        "slice": "slice-a",
        "nodes": [
            {"id": "R1", "type": "requirement", "kind": "business", "summary": "req 1"},
            {"id": "R2", "type": "requirement", "kind": "business", "summary": "req 2"},
            {"id": "D1", "type": "design", "kind": "rule", "origin": "design", "summary": "d1"},
            {"id": "D2", "type": "design", "kind": "rule", "origin": "design", "summary": "d2"},
            {"id": "D3", "type": "design", "kind": "rule", "origin": "design", "summary": "d3"},
            {"id": "BD1", "type": "design", "kind": "rule", "origin": "build-delta", "summary": "delta 1"},
            {"id": "BD2", "type": "design", "kind": "edge_case", "origin": "build-delta", "summary": "delta 2"},
            {"id": "C_TOP", "type": "code", "kind": "symbol", "anchor": "src/a.py#top"},
            {"id": "C_MID", "type": "code", "kind": "symbol", "anchor": "src/b.py#mid"},
            {"id": "C_REQ", "type": "code", "kind": "symbol", "anchor": "src/c.py#req"},
            {"id": "C_FOURTH", "type": "code", "kind": "symbol", "anchor": "src/d.py#fourth"},
            {"id": "C_LOW", "type": "code", "kind": "symbol", "anchor": "src/e.py#low"},
        ],
        "edges": [
            {"from": "R1", "to": "D1", "relation": "realized_by"},
            {"from": "R2", "to": "D1", "relation": "bounded_by"},
            {"from": "R1", "to": "D2", "relation": "constrained_by"},
            {"from": "D1", "to": "C_TOP", "relation": "implemented_by"},
            {"from": "D2", "to": "C_TOP", "relation": "implemented_by"},
            {"from": "D3", "to": "C_TOP", "relation": "implemented_by"},
            {"from": "D1", "to": "C_MID", "relation": "implemented_by"},
            {"from": "D2", "to": "C_MID", "relation": "implemented_by"},
            {"from": "D1", "to": "C_REQ", "relation": "implemented_by"},
            {"from": "D2", "to": "C_FOURTH", "relation": "implemented_by"},
            {"from": "D3", "to": "C_FOURTH", "relation": "implemented_by"},
            {"from": "BD1", "to": "C_LOW", "relation": "implemented_by"},
        ],
    }

    hotspots, build_delta_ids, warning = parse_trace_signals(trace_doc)

    assert warning is None
    assert build_delta_ids == ("BD1", "BD2")
    assert len(hotspots) == 3
    assert hotspots[0].anchor == "src/a.py#top"
    assert hotspots[0].design_count == 3
    assert hotspots[0].requirement_count == 2
    assert hotspots[1].anchor == "src/b.py#mid"
    assert hotspots[1].design_count == 2
    assert hotspots[1].requirement_count == 2
    assert hotspots[2].anchor == "src/d.py#fourth"
    assert hotspots[2].design_count == 2
    assert hotspots[2].requirement_count == 1


def test_parse_trace_signals_handles_invalid_schema_and_non_dict() -> None:
    hotspots, deltas, warning = parse_trace_signals({"schemaVersion": 2, "nodes": [], "edges": []})
    assert hotspots == ()
    assert deltas == ()
    assert warning is not None
    assert "schemaVersion" in warning

    hotspots2, deltas2, warning2 = parse_trace_signals({"schemaVersion": 1, "nodes": "bad", "edges": []})
    assert hotspots2 == ()
    assert deltas2 == ()
    assert warning2 is not None


def test_has_substantive_structural_delta_filters_no_delta_variants() -> None:
    no_delta_docs = [
        "# Build\n\n## Structural Delta\n\nNone\n",
        "# Build\n\n## Structural Delta\n\nNone — implementation matches Approved Design (revision 1).\n",
        "# Build\n\n## Structural Delta\n\n- None\n* N/A\n> No structural delta.\n",
        "# Build\n\n## Structural Delta\n\n| Location | Delta | Impact |\n| --- | --- | --- |\n| - | `No deviations` | - |\n",
        "# Build\n\n## 结构偏差\n\n<!-- comment only -->\n无 — 实现与已批准设计完全一致。\n\n## 验证与覆盖\n\nreal text\n",
        "# Build\n\n## 结构偏差\n\n- 无偏差\n\n## 验证与覆盖\n\nsomething\n",
    ]
    for doc in no_delta_docs:
        assert has_substantive_structural_delta(doc) is False, f"Expected False for:\n{doc}"

    delta_docs = [
        "# Build\n\n## Structural Delta\n\n| Location | Delta | Impact |\n| --- | --- | --- |\n| `tests/test_cli.py` | added e2e test | out_of_bounds |\n",
        "# Build\n\n## 结构偏差\n\n- `src/app.py`: 调整参数默认值\n\n## 验证与覆盖\n",
    ]
    for doc in delta_docs:
        assert has_substantive_structural_delta(doc) is True, f"Expected True for:\n{doc}"


def test_build_run_summary_branch_fallback_corrupt_trace_and_priority_order(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    init_git_repo(repo_root)

    run_branch = "cw-loop/run-test-01"
    subprocess.run(["git", "-C", str(repo_root), "checkout", "-b", run_branch], check=True, capture_output=True)

    # slice-a: hotspot only
    slice_a_dir = repo_root / ".cw" / "slices" / "slice-a"
    slice_a_dir.mkdir(parents=True)
    (slice_a_dir / "trace.json").write_text(
        json.dumps(
            {
                "schemaVersion": 1,
                "nodes": [
                    {"id": "R1", "type": "requirement", "kind": "business", "summary": "r1"},
                    {"id": "D1", "type": "design", "kind": "rule", "origin": "design", "summary": "d1"},
                    {"id": "D2", "type": "design", "kind": "rule", "origin": "design", "summary": "d2"},
                    {"id": "C1", "type": "code", "kind": "symbol", "anchor": "src/core.py#dispatch"},
                ],
                "edges": [
                    {"from": "R1", "to": "D1", "relation": "realized_by"},
                    {"from": "D1", "to": "C1", "relation": "implemented_by"},
                    {"from": "D2", "to": "C1", "relation": "implemented_by"},
                ],
            }
        ),
        encoding="utf-8",
    )
    (slice_a_dir / "build-design.md").write_text("## Structural Delta\n\n- None\n", encoding="utf-8")
    commit_a = commit_all(repo_root, "slice-a")

    # slice-b: conflict_merged + build-delta + structural delta
    slice_b_dir = repo_root / ".cw" / "slices" / "slice-b"
    slice_b_dir.mkdir(parents=True)
    (slice_b_dir / "trace.json").write_text(
        json.dumps(
            {
                "schemaVersion": 1,
                "nodes": [
                    {"id": "BD1", "type": "design", "kind": "rule", "origin": "build-delta", "summary": "bd1"},
                ],
                "edges": [],
            }
        ),
        encoding="utf-8",
    )
    (slice_b_dir / "build-design.md").write_text(
        "## Structural Delta\n\n| Loc | Delta |\n| --- | --- |\n| `a.py` | changed |\n",
        encoding="utf-8",
    )
    commit_b = commit_all(repo_root, "slice-b")

    # slice-c: corrupt trace.json + conflict_merged retained
    slice_c_dir = repo_root / ".cw" / "slices" / "slice-c"
    slice_c_dir.mkdir(parents=True)
    (slice_c_dir / "trace.json").write_text("{corrupt json", encoding="utf-8")
    commit_c = commit_all(repo_root, "slice-c")

    # Delete run branch after switching back to main to verify merged_commit fallback.
    subprocess.run(["git", "-C", str(repo_root), "checkout", "main"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo_root), "branch", "-D", run_branch], check=True, capture_output=True)

    run_state = RunState(
        run_id="run-test-01",
        repo_root=repo_root,
        run_branch=run_branch,
        agent_cmd="echo ok",
        status=RunStatus.COMPLETED,
        slices=(
            make_slice_state("slice-a", 0, SliceStatus.COMPLETED, merged_commit=commit_a),
            make_slice_state("slice-b", 1, SliceStatus.COMPLETED, merged_commit=commit_b, conflict_merged=True),
            make_slice_state("slice-c", 2, SliceStatus.COMPLETED, merged_commit=commit_c, conflict_merged=True),
        ),
        created_at="2026-12-29T10:00:00+00:00",
        updated_at="2026-12-29T10:15:00+00:00",
    )

    report = build_run_summary(repo_root, run_state)
    assert [entry.slice_id for entry in report.highlighted_entries] == ["slice-b", "slice-c", "slice-a"]
    assert report.highlighted_entries[0].conflict_merged is True
    assert report.highlighted_entries[0].build_delta_ids == ("BD1",)
    assert report.highlighted_entries[0].has_structural_delta is True
    assert report.highlighted_entries[1].conflict_merged is True
    assert report.highlighted_entries[1].warning is not None
    assert "corrupt" in report.highlighted_entries[1].warning.lower() or "malformed" in report.highlighted_entries[1].warning.lower()

    rendered = format_run_summary(report)
    assert "=== Run Summary ===" in rendered
    assert "slice-b [conflict-merged, design-drift]" in rendered
    assert "src/core.py#dispatch (2 designs / 1 reqs)" in rendered
    assert "git checkout cw-loop/run-test-01 && run /cw-walkthrough --slice slice-b" in rendered
    assert "main branch untouched; not auto-merged" in rendered


def test_build_run_summary_no_signals_and_missing_commit_warning(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    init_git_repo(repo_root)

    run_state = RunState(
        run_id="run-clean",
        repo_root=repo_root,
        run_branch="cw-loop/run-missing",
        agent_cmd="echo ok",
        status=RunStatus.COMPLETED,
        slices=(
            make_slice_state("slice-a", 0, SliceStatus.COMPLETED, merged_commit=None),
        ),
    )
    report = build_run_summary(repo_root, run_state)
    assert report.highlighted_entries == ()
    assert report.entries[0].warning is not None

    rendered = format_run_summary(report)
    assert "No high-risk signals detected (no hotspots, auto conflict merges, or design drift)." in rendered
    assert "/cw-walkthrough" not in rendered


def test_format_run_status_active_lock_and_terminal_zero_interrupts(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    init_git_repo(repo_root)

    from cw_loop.checkpoint import create_run_checkpoint, save_run_status, save_slice_checkpoint
    from cw_loop.scope import PlannedSlice, SliceClassification

    # Non-terminal paused run with active lock hides resume hint.
    planned = (
        PlannedSlice(slice_id="slice-a", blocked_by=(), classification=SliceClassification.PENDING),
        PlannedSlice(slice_id="slice-b", blocked_by=("slice-a",), classification=SliceClassification.PENDING),
        PlannedSlice(slice_id="slice-c", blocked_by=("slice-b",), classification=SliceClassification.PENDING),
    )
    created = create_run_checkpoint(repo_root, "run-1", "cw-loop/run-1", "echo ok", planned)
    save_slice_checkpoint(
        repo_root,
        created.run_id,
        make_slice_state(
            "slice-a",
            0,
            SliceStatus.FAILED,
            error_code="MERGE_REVERIFY_FAILED",
            error_message="tests failed",
        ),
    )
    save_slice_checkpoint(
        repo_root,
        created.run_id,
        make_slice_state(
            "slice-b",
            1,
            SliceStatus.PENDING,
            blocked_by=("slice-a",),
        ),
    )
    save_slice_checkpoint(
        repo_root,
        created.run_id,
        make_slice_state(
            "slice-c",
            2,
            SliceStatus.AWAITING_DESIGN_APPROVAL,
            blocked_by=("slice-b",),
            worktree_path="/tmp/wt/slice-c",
        ),
    )
    save_run_status(repo_root, created.run_id, RunStatus.PAUSED)

    from cw_loop.checkpoint import acquire_run_lock

    with acquire_run_lock(repo_root, created.run_id):
        active_snap = inspect_run_status(repo_root, created.run_id)
        assert active_snap is not None
        assert active_snap.is_active_locked is True
        assert active_snap.effective_slice_statuses["slice-b"] == "blocked"
        assert len(active_snap.pending_interrupts) == 2

        active_text = format_run_status(active_snap, repo_root, total_recorded_runs=1)
        assert "Status: paused (active)" in active_text
        assert "Resume:" not in active_text
        assert "slice-a [build/merge failure]" in active_text
        assert "slice-c [design approval]" in active_text

        list_text = format_run_list((active_snap.run_state,), repo_root, frozenset({created.run_id}))
        assert "paused (active)" in list_text
        assert "2 pending" in list_text

    # Unlocked paused run shows Resume hint.
    paused_snap = inspect_run_status(repo_root, created.run_id)
    assert paused_snap is not None
    assert paused_snap.is_active_locked is False
    paused_text = format_run_status(paused_snap, repo_root, total_recorded_runs=2)
    assert "Status: paused |" in paused_text
    assert f"Resume: cw-loop resume --repo {repo_root} run-1" in paused_text
    assert "2 recorded run(s)" in paused_text

    # Aborted terminal run reports 0 pending interrupts and includes Run Summary.
    save_run_status(repo_root, created.run_id, RunStatus.ABORTED)
    aborted_snap = inspect_run_status(repo_root, created.run_id)
    assert aborted_snap is not None
    assert aborted_snap.pending_interrupts == ()
    assert aborted_snap.summary_report is not None
    aborted_text = format_run_status(aborted_snap, repo_root, total_recorded_runs=2)
    assert "Pending Interrupts:" not in aborted_text
    assert "=== Run Summary ===" in aborted_text

    aborted_list_text = format_run_list((aborted_snap.run_state,), repo_root, frozenset())
    assert "0 pending" in aborted_list_text
