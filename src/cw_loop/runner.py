from __future__ import annotations

import secrets
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone

from cw_loop.agent import (
    AgentContractError,
    AgentInvocation,
    AgentPhase,
    run_headless_agent,
    verify_build_artifacts,
    verify_design_artifacts,
)
from cw_loop.git_ops import (
    GitOperationError,
    cleanup_slice_worktree,
    commit_and_merge_slice,
    create_run_branch,
    create_slice_worktree,
)
from cw_loop.scope import RunScope


@dataclass(frozen=True)
class SliceExecutionRecord:
    slice_id: str
    merged_commit: str


@dataclass(frozen=True)
class RunResult:
    run_id: str
    run_branch: str
    completed_slices: tuple[SliceExecutionRecord, ...]
    failed_slice_id: str | None
    error_code: str | None
    error_message: str | None


def run_serial_loop(
    scope: RunScope,
    agent_cmd: str,
    on_event: Callable[[str], None] | None = None,
) -> RunResult:
    run_id = generate_run_id()
    run_branch = create_run_branch(scope.repo_root, run_id)
    emit_event(on_event, f"Created Run Branch: {run_branch}")

    queued_slice_ids = scope.queued_ids()
    total_queued = len(queued_slice_ids)
    completed_records: list[SliceExecutionRecord] = []

    for index, slice_id in enumerate(queued_slice_ids, start=1):
        required_artifacts = build_required_artifact_paths(slice_id)
        worktree = None
        current_phase = AgentPhase.DESIGN
        try:
            worktree = create_slice_worktree(scope.repo_root, run_id, run_branch, slice_id)

            design_invocation = AgentInvocation(
                phase=AgentPhase.DESIGN,
                slice_id=slice_id,
                worktree_path=worktree.worktree_path,
                run_branch=run_branch,
                repo_root=scope.repo_root,
            )
            run_headless_agent(agent_cmd, design_invocation)
            verify_design_artifacts(worktree.worktree_path, slice_id)

            current_phase = AgentPhase.BUILD
            build_invocation = AgentInvocation(
                phase=AgentPhase.BUILD,
                slice_id=slice_id,
                worktree_path=worktree.worktree_path,
                run_branch=run_branch,
                repo_root=scope.repo_root,
            )
            run_headless_agent(agent_cmd, build_invocation)
            verify_build_artifacts(worktree.worktree_path, slice_id)

            merged_commit = commit_and_merge_slice(
                scope.repo_root,
                run_branch,
                worktree,
                required_artifacts,
            )
            record = SliceExecutionRecord(slice_id=slice_id, merged_commit=merged_commit)
            completed_records.append(record)
            emit_event(
                on_event,
                f"[{index}/{total_queued}] {slice_id}: design -> ok | build -> ok | merged into {run_branch}",
            )
        except (AgentContractError, GitOperationError) as error:
            emit_event(
                on_event,
                f"[{index}/{total_queued}] {slice_id}: {current_phase.value} -> failed",
            )
            return RunResult(
                run_id=run_id,
                run_branch=run_branch,
                completed_slices=tuple(completed_records),
                failed_slice_id=slice_id,
                error_code=error.code,
                error_message=error.message,
            )
        finally:
            if worktree is not None:
                cleanup_slice_worktree(scope.repo_root, worktree)

    return RunResult(
        run_id=run_id,
        run_branch=run_branch,
        completed_slices=tuple(completed_records),
        failed_slice_id=None,
        error_code=None,
        error_message=None,
    )


def generate_run_id() -> str:
    timestamp_text = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    random_suffix = secrets.token_hex(3)
    return f"{timestamp_text}-{random_suffix}"


def build_required_artifact_paths(slice_id: str) -> tuple[str, ...]:
    return (
        f".cw/slices/{slice_id}/design.md",
        f".cw/slices/{slice_id}/build-design.md",
        f".cw/slices/{slice_id}/trace.json",
        ".cw/state.json",
    )


def emit_event(callback: Callable[[str], None] | None, message: str) -> None:
    if callback is not None:
        callback(message)
