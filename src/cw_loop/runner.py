from __future__ import annotations

import os
import secrets
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path

from cw_loop.agent import (
    AGENT_CMD_ENV_VAR,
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
    RunState,
    RunStatus,
    SliceState,
    SliceStatus,
    acquire_run_lock,
    create_run_checkpoint,
    load_run_checkpoint,
    save_run_status,
    save_slice_checkpoint,
)
from cw_loop.git_ops import (
    GitOperationError,
    SliceWorktree,
    cleanup_slice_worktree,
    commit_and_merge_slice,
    create_run_branch,
    create_slice_worktree,
    prune_stale_worktree_state,
    resolve_branch_commit,
)
from cw_loop.scope import PlannedSlice, RunScope, SliceClassification, resolve_git_repository_root


class DesignDecisionAction(str, Enum):
    APPROVE = "approve"
    REVISE = "revise"
    RETRY = "retry"
    SKIP = "skip"
    ABORT = "abort"
    QUIT = "quit"


@dataclass(frozen=True)
class DesignInterruptContext:
    run_id: str
    run_branch: str
    slice_id: str
    slice_index: int
    total_slices: int
    design_attempt: int
    design_file_path: Path
    design_summary: str
    last_error: str | None = None


@dataclass(frozen=True)
class DesignDecision:
    action: DesignDecisionAction
    feedback: str | None = None


@dataclass(frozen=True)
class SliceExecutionRecord:
    slice_id: str
    merged_commit: str


@dataclass(frozen=True)
class RunResult:
    run_id: str
    run_branch: str
    status: RunStatus
    completed_slices: tuple[SliceExecutionRecord, ...]
    skipped_slices: tuple[str, ...]
    paused_slice_id: str | None
    failed_slice_id: str | None
    error_code: str | None
    error_message: str | None


def run_serial_loop(
    scope: RunScope,
    agent_cmd: str,
    on_design_interrupt: Callable[[DesignInterruptContext], DesignDecision],
    on_event: Callable[[str], None] | None = None,
) -> RunResult:
    run_id = generate_run_id()
    run_branch = create_run_branch(scope.repo_root, run_id)
    emit_event(on_event, f"Created Run Branch: {run_branch} (Run ID: {run_id})")

    queued_slices = collect_queued_planned_slices(scope)
    run_state = create_run_checkpoint(
        repo_root=scope.repo_root,
        run_id=run_id,
        run_branch=run_branch,
        agent_cmd=agent_cmd,
        queued_slices=queued_slices,
    )

    with acquire_run_lock(scope.repo_root, run_id):
        return execute_run_state(run_state, on_design_interrupt, on_event)


def resume_run(
    repo_root: Path,
    on_design_interrupt: Callable[[DesignInterruptContext], DesignDecision],
    run_id: str | None = None,
    cli_agent_cmd: str | None = None,
    on_event: Callable[[str], None] | None = None,
) -> RunResult:
    resolved_root = resolve_git_repository_root(repo_root)
    loaded_state = load_run_checkpoint(resolved_root, run_id)

    with acquire_run_lock(resolved_root, loaded_state.run_id):
        verify_run_branch_exists(resolved_root, loaded_state.run_branch)
        effective_agent_cmd = resolve_resumed_agent_command(cli_agent_cmd, loaded_state.agent_cmd)
        save_run_status(
            resolved_root,
            loaded_state.run_id,
            RunStatus.RUNNING,
            agent_cmd=effective_agent_cmd,
        )

        completed_count = count_completed_slices(loaded_state.slices)
        total_count = len(loaded_state.slices)
        emit_event(
            on_event,
            f"Resuming Run {loaded_state.run_id} on {loaded_state.run_branch} "
            f"({completed_count}/{total_count} completed)",
        )

        active_state = replace(
            loaded_state,
            repo_root=resolved_root,
            status=RunStatus.RUNNING,
            agent_cmd=effective_agent_cmd,
        )
        return execute_run_state(active_state, on_design_interrupt, on_event)


def execute_run_state(
    run_state: RunState,
    on_design_interrupt: Callable[[DesignInterruptContext], DesignDecision],
    on_event: Callable[[str], None] | None,
) -> RunResult:
    repo_root = run_state.repo_root
    run_id = run_state.run_id
    run_branch = run_state.run_branch
    agent_cmd = run_state.agent_cmd
    total_slices = len(run_state.slices)

    completed_records = extract_completed_records(run_state.slices)
    skipped_slice_ids = extract_skipped_slice_ids(run_state.slices)

    for slice_index, initial_slice in enumerate(run_state.slices, start=1):
        if initial_slice.status == SliceStatus.COMPLETED or initial_slice.status == SliceStatus.SKIPPED:
            continue

        current_slice, worktree = prepare_slice_for_execution(
            repo_root=repo_root,
            run_id=run_id,
            run_branch=run_branch,
            agent_cmd=agent_cmd,
            slice_state=initial_slice,
            slice_index=slice_index,
            total_slices=total_slices,
            on_event=on_event,
        )

        if current_slice.status == SliceStatus.AWAITING_DESIGN_APPROVAL:
            interrupt_outcome, current_slice = handle_design_interrupt_loop(
                repo_root=repo_root,
                run_id=run_id,
                run_branch=run_branch,
                agent_cmd=agent_cmd,
                slice_state=current_slice,
                worktree=worktree,
                slice_index=slice_index,
                total_slices=total_slices,
                remaining_slices=run_state.slices[slice_index:],
                on_design_interrupt=on_design_interrupt,
                on_event=on_event,
            )
            if interrupt_outcome == DesignDecisionAction.QUIT:
                save_run_status(repo_root, run_id, RunStatus.PAUSED)
                return RunResult(
                    run_id=run_id,
                    run_branch=run_branch,
                    status=RunStatus.PAUSED,
                    completed_slices=tuple(completed_records),
                    skipped_slices=tuple(skipped_slice_ids),
                    paused_slice_id=current_slice.slice_id,
                    failed_slice_id=None,
                    error_code=None,
                    error_message=None,
                )
            if interrupt_outcome == DesignDecisionAction.ABORT:
                save_run_status(repo_root, run_id, RunStatus.ABORTED)
                return RunResult(
                    run_id=run_id,
                    run_branch=run_branch,
                    status=RunStatus.ABORTED,
                    completed_slices=tuple(completed_records),
                    skipped_slices=tuple(skipped_slice_ids),
                    paused_slice_id=None,
                    failed_slice_id=None,
                    error_code=None,
                    error_message=None,
                )
            if interrupt_outcome == DesignDecisionAction.SKIP:
                skipped_slice_ids.append(current_slice.slice_id)
                continue

        build_record, failure_error = execute_build_and_merge(
            repo_root=repo_root,
            run_id=run_id,
            run_branch=run_branch,
            agent_cmd=agent_cmd,
            slice_state=current_slice,
            worktree=worktree,
            slice_index=slice_index,
            total_slices=total_slices,
            on_event=on_event,
        )
        if failure_error is not None:
            save_run_status(repo_root, run_id, RunStatus.FAILED)
            return RunResult(
                run_id=run_id,
                run_branch=run_branch,
                status=RunStatus.FAILED,
                completed_slices=tuple(completed_records),
                skipped_slices=tuple(skipped_slice_ids),
                paused_slice_id=None,
                failed_slice_id=current_slice.slice_id,
                error_code=failure_error.code,
                error_message=failure_error.message,
            )
        if build_record is not None:
            completed_records.append(build_record)

    save_run_status(repo_root, run_id, RunStatus.COMPLETED)
    return RunResult(
        run_id=run_id,
        run_branch=run_branch,
        status=RunStatus.COMPLETED,
        completed_slices=tuple(completed_records),
        skipped_slices=tuple(skipped_slice_ids),
        paused_slice_id=None,
        failed_slice_id=None,
        error_code=None,
        error_message=None,
    )


def prepare_slice_for_execution(
    repo_root: Path,
    run_id: str,
    run_branch: str,
    agent_cmd: str,
    slice_state: SliceState,
    slice_index: int,
    total_slices: int,
    on_event: Callable[[str], None] | None,
) -> tuple[SliceState, SliceWorktree]:
    slice_id = slice_state.slice_id

    if slice_state.status == SliceStatus.PENDING:
        worktree = create_slice_worktree(repo_root, run_id, run_branch, slice_id)
        designing_state = bind_worktree_to_slice(slice_state, worktree, SliceStatus.DESIGNING)
        save_slice_checkpoint(repo_root, run_id, designing_state)
        after_design = run_design_attempt(
            repo_root=repo_root,
            run_id=run_id,
            run_branch=run_branch,
            agent_cmd=agent_cmd,
            slice_state=designing_state,
            worktree=worktree,
            slice_index=slice_index,
            total_slices=total_slices,
            feedback=None,
            on_event=on_event,
        )
        return after_design, worktree

    if slice_state.status == SliceStatus.DESIGNING:
        worktree = recreate_clean_worktree(repo_root, run_id, run_branch, slice_state)
        designing_state = bind_worktree_to_slice(slice_state, worktree, SliceStatus.DESIGNING)
        save_slice_checkpoint(repo_root, run_id, designing_state)
        after_design = run_design_attempt(
            repo_root=repo_root,
            run_id=run_id,
            run_branch=run_branch,
            agent_cmd=agent_cmd,
            slice_state=designing_state,
            worktree=worktree,
            slice_index=slice_index,
            total_slices=total_slices,
            feedback=slice_state.last_feedback,
            on_event=on_event,
        )
        return after_design, worktree

    if slice_state.status == SliceStatus.AWAITING_DESIGN_APPROVAL:
        existing_worktree = reconstruct_existing_worktree(slice_state)
        if existing_worktree is not None:
            return slice_state, existing_worktree

        emit_event(
            on_event,
            f"Warning: Temporary worktree for '{slice_id}' was missing; recreating from {run_branch}.",
        )
        worktree = recreate_clean_worktree(repo_root, run_id, run_branch, slice_state)
        if slice_state.design_snapshot is not None and slice_state.design_snapshot.strip() != "":
            write_design_snapshot(worktree.worktree_path, slice_id, slice_state.design_snapshot)
            emit_event(
                on_event,
                f"Warning: Restored persisted design snapshot for '{slice_id}'; "
                "any unpersisted manual edits made after pausing were lost.",
            )
            healed_state = bind_worktree_to_slice(
                slice_state,
                worktree,
                SliceStatus.AWAITING_DESIGN_APPROVAL,
            )
            save_slice_checkpoint(repo_root, run_id, healed_state)
            return healed_state, worktree

        designing_state = bind_worktree_to_slice(slice_state, worktree, SliceStatus.DESIGNING)
        save_slice_checkpoint(repo_root, run_id, designing_state)
        after_design = run_design_attempt(
            repo_root=repo_root,
            run_id=run_id,
            run_branch=run_branch,
            agent_cmd=agent_cmd,
            slice_state=designing_state,
            worktree=worktree,
            slice_index=slice_index,
            total_slices=total_slices,
            feedback=slice_state.last_feedback,
            on_event=on_event,
        )
        return after_design, worktree

    if slice_state.status == SliceStatus.DESIGN_APPROVED:
        existing_worktree = reconstruct_existing_worktree(slice_state)
        if existing_worktree is not None:
            is_design_valid = check_design_valid_quietly(existing_worktree.worktree_path, slice_id)
            if is_design_valid:
                return slice_state, existing_worktree

        emit_event(
            on_event,
            f"Warning: Recreating worktree for approved slice '{slice_id}' from {run_branch}.",
        )
        worktree = recreate_clean_worktree(repo_root, run_id, run_branch, slice_state)
        if slice_state.design_snapshot is not None and slice_state.design_snapshot.strip() != "":
            write_design_snapshot(worktree.worktree_path, slice_id, slice_state.design_snapshot)
        healed_state = bind_worktree_to_slice(slice_state, worktree, SliceStatus.DESIGN_APPROVED)
        save_slice_checkpoint(repo_root, run_id, healed_state)
        return healed_state, worktree

    # BUILDING crash recovery: always start from a clean worktree with the approved snapshot.
    emit_event(
        on_event,
        f"Warning: Recovering interrupted build for '{slice_id}' on a clean worktree from {run_branch}.",
    )
    worktree = recreate_clean_worktree(repo_root, run_id, run_branch, slice_state)
    if slice_state.design_snapshot is not None and slice_state.design_snapshot.strip() != "":
        write_design_snapshot(worktree.worktree_path, slice_id, slice_state.design_snapshot)
    healed_state = bind_worktree_to_slice(slice_state, worktree, SliceStatus.DESIGN_APPROVED)
    save_slice_checkpoint(repo_root, run_id, healed_state)
    return healed_state, worktree


def run_design_attempt(
    repo_root: Path,
    run_id: str,
    run_branch: str,
    agent_cmd: str,
    slice_state: SliceState,
    worktree: SliceWorktree,
    slice_index: int,
    total_slices: int,
    feedback: str | None,
    on_event: Callable[[str], None] | None,
) -> SliceState:
    next_attempt = slice_state.design_attempts + 1
    invocation = AgentInvocation(
        phase=AgentPhase.DESIGN,
        slice_id=slice_state.slice_id,
        worktree_path=worktree.worktree_path,
        run_branch=run_branch,
        repo_root=repo_root,
        feedback=feedback,
    )
    try:
        run_headless_agent(agent_cmd, invocation)
        verify_design_artifacts(worktree.worktree_path, slice_state.slice_id)
    except AgentContractError as error:
        emit_event(
            on_event,
            f"[{slice_index}/{total_slices}] {slice_state.slice_id}: "
            f"design -> failed (attempt {next_attempt}: [{error.code}] {error.message})",
        )
        failed_design_state = replace(
            slice_state,
            status=SliceStatus.AWAITING_DESIGN_APPROVAL,
            design_attempts=next_attempt,
            last_feedback=feedback,
            error_code=error.code,
            error_message=error.message,
        )
        save_slice_checkpoint(repo_root, run_id, failed_design_state)
        return failed_design_state

    design_snapshot = read_design_file_text(worktree.worktree_path, slice_state.slice_id)
    emit_event(
        on_event,
        f"[{slice_index}/{total_slices}] {slice_state.slice_id}: "
        f"design -> ready for review (attempt {next_attempt})",
    )
    ready_state = replace(
        slice_state,
        status=SliceStatus.AWAITING_DESIGN_APPROVAL,
        design_attempts=next_attempt,
        design_snapshot=design_snapshot,
        last_feedback=feedback,
        error_code=None,
        error_message=None,
    )
    save_slice_checkpoint(repo_root, run_id, ready_state)
    return ready_state


def handle_design_interrupt_loop(
    repo_root: Path,
    run_id: str,
    run_branch: str,
    agent_cmd: str,
    slice_state: SliceState,
    worktree: SliceWorktree,
    slice_index: int,
    total_slices: int,
    remaining_slices: tuple[SliceState, ...],
    on_design_interrupt: Callable[[DesignInterruptContext], DesignDecision],
    on_event: Callable[[str], None] | None,
) -> tuple[DesignDecisionAction, SliceState]:
    current_state = slice_state
    design_file_path = worktree.worktree_path / ".cw" / "slices" / current_state.slice_id / "design.md"

    while True:
        design_summary = extract_design_summary(worktree.worktree_path, current_state.slice_id)
        last_error_text = format_slice_error(current_state.error_code, current_state.error_message)
        interrupt_context = DesignInterruptContext(
            run_id=run_id,
            run_branch=run_branch,
            slice_id=current_state.slice_id,
            slice_index=slice_index,
            total_slices=total_slices,
            design_attempt=current_state.design_attempts,
            design_file_path=design_file_path,
            design_summary=design_summary,
            last_error=last_error_text,
        )
        decision = on_design_interrupt(interrupt_context)

        if decision.action == DesignDecisionAction.APPROVE:
            try:
                verify_design_artifacts(worktree.worktree_path, current_state.slice_id)
            except AgentContractError as error:
                emit_event(
                    on_event,
                    f"Design validation failed for '{current_state.slice_id}': [{error.code}] {error.message}",
                )
                current_state = replace(
                    current_state,
                    error_code=error.code,
                    error_message=error.message,
                )
                save_slice_checkpoint(repo_root, run_id, current_state)
                continue

            approved_snapshot = read_design_file_text(worktree.worktree_path, current_state.slice_id)
            approved_state = replace(
                current_state,
                status=SliceStatus.DESIGN_APPROVED,
                design_snapshot=approved_snapshot,
                error_code=None,
                error_message=None,
            )
            save_slice_checkpoint(repo_root, run_id, approved_state)
            return DesignDecisionAction.APPROVE, approved_state

        if decision.action == DesignDecisionAction.REVISE:
            designing_state = replace(
                current_state,
                status=SliceStatus.DESIGNING,
                last_feedback=decision.feedback,
                error_code=None,
                error_message=None,
            )
            save_slice_checkpoint(repo_root, run_id, designing_state)
            current_state = run_design_attempt(
                repo_root=repo_root,
                run_id=run_id,
                run_branch=run_branch,
                agent_cmd=agent_cmd,
                slice_state=designing_state,
                worktree=worktree,
                slice_index=slice_index,
                total_slices=total_slices,
                feedback=decision.feedback,
                on_event=on_event,
            )
            continue

        if decision.action == DesignDecisionAction.RETRY:
            designing_state = replace(
                current_state,
                status=SliceStatus.DESIGNING,
                last_feedback=None,
                error_code=None,
                error_message=None,
            )
            save_slice_checkpoint(repo_root, run_id, designing_state)
            current_state = run_design_attempt(
                repo_root=repo_root,
                run_id=run_id,
                run_branch=run_branch,
                agent_cmd=agent_cmd,
                slice_state=designing_state,
                worktree=worktree,
                slice_index=slice_index,
                total_slices=total_slices,
                feedback=None,
                on_event=on_event,
            )
            continue

        if decision.action == DesignDecisionAction.SKIP:
            cleanup_slice_worktree(repo_root, worktree)
            skipped_state = replace(
                current_state,
                status=SliceStatus.SKIPPED,
                worktree_path=None,
                slice_branch=None,
                base_commit=None,
                error_code=None,
                error_message=None,
            )
            save_slice_checkpoint(repo_root, run_id, skipped_state)
            emit_event(
                on_event,
                f"[{slice_index}/{total_slices}] {current_state.slice_id}: skipped by user",
            )
            emit_skip_dependency_warnings(current_state.slice_id, remaining_slices, on_event)
            return DesignDecisionAction.SKIP, skipped_state

        if decision.action == DesignDecisionAction.ABORT:
            cleanup_slice_worktree(repo_root, worktree)
            aborted_state = replace(
                current_state,
                worktree_path=None,
                slice_branch=None,
                base_commit=None,
            )
            save_slice_checkpoint(repo_root, run_id, aborted_state)
            return DesignDecisionAction.ABORT, aborted_state

        return DesignDecisionAction.QUIT, current_state


def execute_build_and_merge(
    repo_root: Path,
    run_id: str,
    run_branch: str,
    agent_cmd: str,
    slice_state: SliceState,
    worktree: SliceWorktree,
    slice_index: int,
    total_slices: int,
    on_event: Callable[[str], None] | None,
) -> tuple[SliceExecutionRecord | None, AgentContractError | GitOperationError | None]:
    slice_id = slice_state.slice_id
    required_artifacts = build_required_artifact_paths(slice_id)
    building_state = replace(
        slice_state,
        status=SliceStatus.BUILDING,
        error_code=None,
        error_message=None,
    )
    save_slice_checkpoint(repo_root, run_id, building_state)

    try:
        build_invocation = AgentInvocation(
            phase=AgentPhase.BUILD,
            slice_id=slice_id,
            worktree_path=worktree.worktree_path,
            run_branch=run_branch,
            repo_root=repo_root,
        )
        run_headless_agent(agent_cmd, build_invocation)
        verify_build_artifacts(worktree.worktree_path, slice_id)
        merged_commit = commit_and_merge_slice(
            repo_root,
            run_branch,
            worktree,
            required_artifacts,
        )
    except (AgentContractError, GitOperationError) as error:
        emit_event(
            on_event,
            f"[{slice_index}/{total_slices}] {slice_id}: build -> failed",
        )
        failed_state = replace(
            building_state,
            status=SliceStatus.FAILED,
            worktree_path=None,
            slice_branch=None,
            base_commit=None,
            error_code=error.code,
            error_message=error.message,
        )
        save_slice_checkpoint(repo_root, run_id, failed_state)
        return None, error
    finally:
        cleanup_slice_worktree(repo_root, worktree)

    completed_state = replace(
        building_state,
        status=SliceStatus.COMPLETED,
        worktree_path=None,
        slice_branch=None,
        base_commit=None,
        merged_commit=merged_commit,
        error_code=None,
        error_message=None,
    )
    save_slice_checkpoint(repo_root, run_id, completed_state)
    emit_event(
        on_event,
        f"[{slice_index}/{total_slices}] {slice_id}: "
        f"design -> approved | build -> ok | merged into {run_branch}",
    )
    record = SliceExecutionRecord(slice_id=slice_id, merged_commit=merged_commit)
    return record, None


def verify_run_branch_exists(repo_root: Path, run_branch: str) -> None:
    try:
        resolve_branch_commit(repo_root, run_branch)
    except GitOperationError as error:
        raise GitOperationError(
            "RUN_BRANCH_MISSING",
            f"Run Branch '{run_branch}' no longer exists.",
        ) from error


def resolve_resumed_agent_command(cli_agent_cmd: str | None, persisted_agent_cmd: str) -> str:
    if cli_agent_cmd is not None:
        return resolve_agent_command(cli_agent_cmd)
    env_agent_cmd = os.environ.get(AGENT_CMD_ENV_VAR)
    if env_agent_cmd is not None:
        return resolve_agent_command(None)
    return resolve_agent_command(persisted_agent_cmd)


def collect_queued_planned_slices(scope: RunScope) -> tuple[PlannedSlice, ...]:
    queued: list[PlannedSlice] = []
    for planned_slice in scope.ordered_slices:
        is_queued = (
            planned_slice.classification == SliceClassification.PENDING
            or planned_slice.classification == SliceClassification.SUSPECTED_COMPLETED
        )
        if is_queued:
            queued.append(planned_slice)
    return tuple(queued)


def count_completed_slices(slices: tuple[SliceState, ...]) -> int:
    completed_count = 0
    for slice_state in slices:
        if slice_state.status == SliceStatus.COMPLETED:
            completed_count += 1
    return completed_count


def extract_completed_records(slices: tuple[SliceState, ...]) -> list[SliceExecutionRecord]:
    records: list[SliceExecutionRecord] = []
    for slice_state in slices:
        if slice_state.status == SliceStatus.COMPLETED and slice_state.merged_commit is not None:
            records.append(
                SliceExecutionRecord(
                    slice_id=slice_state.slice_id,
                    merged_commit=slice_state.merged_commit,
                )
            )
    return records


def extract_skipped_slice_ids(slices: tuple[SliceState, ...]) -> list[str]:
    skipped: list[str] = []
    for slice_state in slices:
        if slice_state.status == SliceStatus.SKIPPED:
            skipped.append(slice_state.slice_id)
    return skipped


def bind_worktree_to_slice(
    slice_state: SliceState,
    worktree: SliceWorktree,
    next_status: SliceStatus,
) -> SliceState:
    return replace(
        slice_state,
        status=next_status,
        worktree_path=str(worktree.worktree_path),
        slice_branch=worktree.slice_branch,
        base_commit=worktree.base_commit,
    )


def reconstruct_existing_worktree(slice_state: SliceState) -> SliceWorktree | None:
    if (
        slice_state.worktree_path is None
        or slice_state.slice_branch is None
        or slice_state.base_commit is None
    ):
        return None
    worktree_path = Path(slice_state.worktree_path)
    if not worktree_path.is_dir():
        return None
    return SliceWorktree(
        slice_id=slice_state.slice_id,
        worktree_path=worktree_path,
        slice_branch=slice_state.slice_branch,
        base_commit=slice_state.base_commit,
    )


def recreate_clean_worktree(
    repo_root: Path,
    run_id: str,
    run_branch: str,
    slice_state: SliceState,
) -> SliceWorktree:
    if slice_state.worktree_path is not None:
        old_path: Path | None = Path(slice_state.worktree_path)
    else:
        old_path = None
    prune_stale_worktree_state(repo_root, old_path, slice_state.slice_branch)
    return create_slice_worktree(repo_root, run_id, run_branch, slice_state.slice_id)


def read_design_file_text(worktree_path: Path, slice_id: str) -> str:
    design_path = worktree_path / ".cw" / "slices" / slice_id / "design.md"
    return design_path.read_text(encoding="utf-8")


def write_design_snapshot(worktree_path: Path, slice_id: str, snapshot_text: str) -> None:
    design_path = worktree_path / ".cw" / "slices" / slice_id / "design.md"
    design_path.parent.mkdir(parents=True, exist_ok=True)
    design_path.write_text(snapshot_text, encoding="utf-8")


def check_design_valid_quietly(worktree_path: Path, slice_id: str) -> bool:
    try:
        verify_design_artifacts(worktree_path, slice_id)
    except AgentContractError:
        return False
    return True


def format_slice_error(error_code: str | None, error_message: str | None) -> str | None:
    if error_code is None and error_message is None:
        return None
    if error_code is not None and error_message is not None:
        return f"[{error_code}] {error_message}"
    if error_code is not None:
        return f"[{error_code}]"
    return error_message


def emit_skip_dependency_warnings(
    skipped_slice_id: str,
    remaining_slices: tuple[SliceState, ...],
    on_event: Callable[[str], None] | None,
) -> None:
    for upcoming_slice in remaining_slices:
        if skipped_slice_id in upcoming_slice.blocked_by:
            emit_event(
                on_event,
                f"Warning: {upcoming_slice.slice_id} depends on skipped {skipped_slice_id}; "
                "ensure upstream code is already in place.",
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
