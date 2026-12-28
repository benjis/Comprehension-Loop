from __future__ import annotations

import os
import secrets
from collections import deque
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

MAX_AUTO_BUILD_ATTEMPTS = 2
IN_PROGRESS_SLICE_STATUSES = frozenset(
    {
        SliceStatus.DESIGNING,
        SliceStatus.AWAITING_DESIGN_APPROVAL,
        SliceStatus.DESIGN_APPROVED,
        SliceStatus.BUILDING,
    }
)
SATISFIED_DEPENDENCY_STATUSES = frozenset({SliceStatus.COMPLETED, SliceStatus.SKIPPED})
TERMINAL_SLICE_STATUSES = frozenset({SliceStatus.COMPLETED, SliceStatus.SKIPPED})


class DesignDecisionAction(str, Enum):
    APPROVE = "approve"
    REVISE = "revise"
    RETRY = "retry"
    SKIP = "skip"
    ABORT = "abort"
    QUIT = "quit"


class BuildDecisionAction(str, Enum):
    RETRY = "retry"
    SKIP = "skip"
    DEFER = "defer"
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
class BuildInterruptContext:
    run_id: str
    run_branch: str
    slice_id: str
    slice_index: int
    total_slices: int
    build_attempts: int
    failure_summary: str
    blocked_downstream: tuple[str, ...]


@dataclass(frozen=True)
class BuildDecision:
    action: BuildDecisionAction


@dataclass(frozen=True)
class SliceExecutionRecord:
    slice_id: str
    merged_commit: str


@dataclass(frozen=True)
class RunResult:
    run_id: str
    run_branch: str
    status: RunStatus
    total_slices: int
    completed_slices: tuple[SliceExecutionRecord, ...]
    skipped_slices: tuple[str, ...]
    failed_slices: tuple[str, ...]
    blocked_slices: tuple[str, ...]
    paused_slice_id: str | None


def run_serial_loop(
    scope: RunScope,
    agent_cmd: str,
    on_design_interrupt: Callable[[DesignInterruptContext], DesignDecision],
    on_build_interrupt: Callable[[BuildInterruptContext], BuildDecision],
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
        return execute_run_state(run_state, on_design_interrupt, on_build_interrupt, on_event)


def resume_run(
    repo_root: Path,
    on_design_interrupt: Callable[[DesignInterruptContext], DesignDecision],
    on_build_interrupt: Callable[[BuildInterruptContext], BuildDecision],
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
        return execute_run_state(active_state, on_design_interrupt, on_build_interrupt, on_event)


def execute_run_state(
    run_state: RunState,
    on_design_interrupt: Callable[[DesignInterruptContext], DesignDecision],
    on_build_interrupt: Callable[[BuildInterruptContext], BuildDecision],
    on_event: Callable[[str], None] | None,
) -> RunResult:
    repo_root = run_state.repo_root
    run_id = run_state.run_id
    run_branch = run_state.run_branch
    agent_cmd = run_state.agent_cmd

    ordered_slice_ids: list[str] = []
    slice_map: dict[str, SliceState] = {}
    slice_position_by_id: dict[str, int] = {}
    for index, slice_state in enumerate(run_state.slices, start=1):
        ordered_slice_ids.append(slice_state.slice_id)
        slice_map[slice_state.slice_id] = slice_state
        slice_position_by_id[slice_state.slice_id] = index

    total_slices = len(ordered_slice_ids)
    deferred_slice_ids: set[str] = set()

    while True:
        selected_slice = select_next_slice(ordered_slice_ids, slice_map, deferred_slice_ids)
        if selected_slice is None:
            failed_ids = collect_failed_slice_ids(ordered_slice_ids, slice_map)
            if len(failed_ids) > 0:
                save_run_status(repo_root, run_id, RunStatus.PAUSED)
                return build_run_result(
                    run_id=run_id,
                    run_branch=run_branch,
                    status=RunStatus.PAUSED,
                    ordered_slice_ids=ordered_slice_ids,
                    slice_map=slice_map,
                    paused_slice_id=failed_ids[0],
                )
            save_run_status(repo_root, run_id, RunStatus.COMPLETED)
            return build_run_result(
                run_id=run_id,
                run_branch=run_branch,
                status=RunStatus.COMPLETED,
                ordered_slice_ids=ordered_slice_ids,
                slice_map=slice_map,
                paused_slice_id=None,
            )

        slice_index = slice_position_by_id[selected_slice.slice_id]

        if selected_slice.status == SliceStatus.FAILED:
            outcome, updated_failed = handle_build_interrupt_loop(
                repo_root=repo_root,
                run_id=run_id,
                run_branch=run_branch,
                agent_cmd=agent_cmd,
                slice_state=selected_slice,
                slice_index=slice_index,
                total_slices=total_slices,
                ordered_slice_ids=ordered_slice_ids,
                slice_map=slice_map,
                deferred_slice_ids=deferred_slice_ids,
                on_build_interrupt=on_build_interrupt,
                on_event=on_event,
            )
            slice_map[updated_failed.slice_id] = updated_failed
            if outcome == "quit":
                save_run_status(repo_root, run_id, RunStatus.PAUSED)
                return build_run_result(
                    run_id=run_id,
                    run_branch=run_branch,
                    status=RunStatus.PAUSED,
                    ordered_slice_ids=ordered_slice_ids,
                    slice_map=slice_map,
                    paused_slice_id=updated_failed.slice_id,
                )
            if outcome == "abort":
                save_run_status(repo_root, run_id, RunStatus.ABORTED)
                return build_run_result(
                    run_id=run_id,
                    run_branch=run_branch,
                    status=RunStatus.ABORTED,
                    ordered_slice_ids=ordered_slice_ids,
                    slice_map=slice_map,
                    paused_slice_id=None,
                )
            continue

        is_resumed_building = selected_slice.status == SliceStatus.BUILDING
        current_slice, worktree = prepare_slice_for_execution(
            repo_root=repo_root,
            run_id=run_id,
            run_branch=run_branch,
            agent_cmd=agent_cmd,
            slice_state=selected_slice,
            slice_index=slice_index,
            total_slices=total_slices,
            on_event=on_event,
        )
        slice_map[current_slice.slice_id] = current_slice

        if current_slice.status == SliceStatus.AWAITING_DESIGN_APPROVAL:
            remaining_slices = collect_remaining_non_terminal_slices(
                current_slice.slice_id,
                ordered_slice_ids,
                slice_map,
            )
            interrupt_outcome, current_slice = handle_design_interrupt_loop(
                repo_root=repo_root,
                run_id=run_id,
                run_branch=run_branch,
                agent_cmd=agent_cmd,
                slice_state=current_slice,
                worktree=worktree,
                slice_index=slice_index,
                total_slices=total_slices,
                remaining_slices=remaining_slices,
                on_design_interrupt=on_design_interrupt,
                on_event=on_event,
            )
            slice_map[current_slice.slice_id] = current_slice
            if interrupt_outcome == DesignDecisionAction.QUIT:
                save_run_status(repo_root, run_id, RunStatus.PAUSED)
                return build_run_result(
                    run_id=run_id,
                    run_branch=run_branch,
                    status=RunStatus.PAUSED,
                    ordered_slice_ids=ordered_slice_ids,
                    slice_map=slice_map,
                    paused_slice_id=current_slice.slice_id,
                )
            if interrupt_outcome == DesignDecisionAction.ABORT:
                save_run_status(repo_root, run_id, RunStatus.ABORTED)
                return build_run_result(
                    run_id=run_id,
                    run_branch=run_branch,
                    status=RunStatus.ABORTED,
                    ordered_slice_ids=ordered_slice_ids,
                    slice_map=slice_map,
                    paused_slice_id=None,
                )
            if interrupt_outcome == DesignDecisionAction.SKIP:
                continue

        initial_failure_summary: str | None = None
        if is_resumed_building:
            initial_failure_summary = format_slice_error(
                current_slice.error_code,
                current_slice.error_message,
            )

        after_build_slice = execute_build_with_retry(
            repo_root=repo_root,
            run_id=run_id,
            run_branch=run_branch,
            agent_cmd=agent_cmd,
            slice_state=current_slice,
            worktree=worktree,
            slice_index=slice_index,
            total_slices=total_slices,
            allow_auto_retry=True,
            increment_first_attempt=(not is_resumed_building),
            initial_failure_summary=initial_failure_summary,
            on_event=on_event,
        )
        slice_map[after_build_slice.slice_id] = after_build_slice

        if after_build_slice.status == SliceStatus.FAILED:
            outcome, resolved_slice = handle_build_interrupt_loop(
                repo_root=repo_root,
                run_id=run_id,
                run_branch=run_branch,
                agent_cmd=agent_cmd,
                slice_state=after_build_slice,
                slice_index=slice_index,
                total_slices=total_slices,
                ordered_slice_ids=ordered_slice_ids,
                slice_map=slice_map,
                deferred_slice_ids=deferred_slice_ids,
                on_build_interrupt=on_build_interrupt,
                on_event=on_event,
            )
            slice_map[resolved_slice.slice_id] = resolved_slice
            if outcome == "quit":
                save_run_status(repo_root, run_id, RunStatus.PAUSED)
                return build_run_result(
                    run_id=run_id,
                    run_branch=run_branch,
                    status=RunStatus.PAUSED,
                    ordered_slice_ids=ordered_slice_ids,
                    slice_map=slice_map,
                    paused_slice_id=resolved_slice.slice_id,
                )
            if outcome == "abort":
                save_run_status(repo_root, run_id, RunStatus.ABORTED)
                return build_run_result(
                    run_id=run_id,
                    run_branch=run_branch,
                    status=RunStatus.ABORTED,
                    ordered_slice_ids=ordered_slice_ids,
                    slice_map=slice_map,
                    paused_slice_id=None,
                )


def select_next_slice(
    ordered_slice_ids: list[str],
    slice_map: dict[str, SliceState],
    deferred_slice_ids: set[str],
) -> SliceState | None:
    for slice_id in ordered_slice_ids:
        slice_state = slice_map[slice_id]
        if slice_state.status in IN_PROGRESS_SLICE_STATUSES:
            return slice_state

    for slice_id in ordered_slice_ids:
        slice_state = slice_map[slice_id]
        if slice_state.status == SliceStatus.FAILED and slice_id not in deferred_slice_ids:
            return slice_state

    for slice_id in ordered_slice_ids:
        slice_state = slice_map[slice_id]
        if slice_state.status != SliceStatus.PENDING:
            continue
        if are_slice_dependencies_satisfied(slice_state, slice_map):
            return slice_state

    return None


def are_slice_dependencies_satisfied(
    slice_state: SliceState,
    slice_map: dict[str, SliceState],
) -> bool:
    for dependency_id in slice_state.blocked_by:
        if dependency_id not in slice_map:
            continue
        dependency_state = slice_map[dependency_id]
        if dependency_state.status not in SATISFIED_DEPENDENCY_STATUSES:
            return False
    return True


def compute_blocked_downstream_ids(
    root_failed_slice_id: str,
    ordered_slice_ids: list[str],
    slice_map: dict[str, SliceState],
) -> tuple[str, ...]:
    dependents_by_id: dict[str, list[str]] = {}
    for slice_id in ordered_slice_ids:
        dependents_by_id[slice_id] = []
    for slice_id in ordered_slice_ids:
        slice_state = slice_map[slice_id]
        for dependency_id in slice_state.blocked_by:
            if dependency_id in dependents_by_id:
                dependents_by_id[dependency_id].append(slice_id)

    visited: set[str] = set()
    queue: deque[str] = deque([root_failed_slice_id])
    while len(queue) > 0:
        current_id = queue.popleft()
        for dependent_id in dependents_by_id.get(current_id, []):
            if dependent_id in visited:
                continue
            dependent_state = slice_map[dependent_id]
            if dependent_state.status in TERMINAL_SLICE_STATUSES:
                continue
            visited.add(dependent_id)
            queue.append(dependent_id)

    ordered_blocked: list[str] = []
    for slice_id in ordered_slice_ids:
        if slice_id in visited:
            ordered_blocked.append(slice_id)
    return tuple(ordered_blocked)


def collect_all_blocked_slice_ids(
    ordered_slice_ids: list[str],
    slice_map: dict[str, SliceState],
    failed_ids: tuple[str, ...],
) -> tuple[str, ...]:
    blocked_set: set[str] = set()
    for failed_id in failed_ids:
        downstream = compute_blocked_downstream_ids(failed_id, ordered_slice_ids, slice_map)
        for downstream_id in downstream:
            blocked_set.add(downstream_id)
    ordered_blocked: list[str] = []
    for slice_id in ordered_slice_ids:
        if slice_id in blocked_set:
            ordered_blocked.append(slice_id)
    return tuple(ordered_blocked)


def collect_failed_slice_ids(
    ordered_slice_ids: list[str],
    slice_map: dict[str, SliceState],
) -> tuple[str, ...]:
    failed_ids: list[str] = []
    for slice_id in ordered_slice_ids:
        if slice_map[slice_id].status == SliceStatus.FAILED:
            failed_ids.append(slice_id)
    return tuple(failed_ids)


def build_run_result(
    run_id: str,
    run_branch: str,
    status: RunStatus,
    ordered_slice_ids: list[str],
    slice_map: dict[str, SliceState],
    paused_slice_id: str | None,
) -> RunResult:
    ordered_states = tuple(slice_map[slice_id] for slice_id in ordered_slice_ids)
    completed_records = extract_completed_records(ordered_states)
    skipped_ids = extract_skipped_slice_ids(ordered_states)
    failed_ids = collect_failed_slice_ids(ordered_slice_ids, slice_map)
    blocked_ids = collect_all_blocked_slice_ids(ordered_slice_ids, slice_map, failed_ids)
    return RunResult(
        run_id=run_id,
        run_branch=run_branch,
        status=status,
        total_slices=len(ordered_slice_ids),
        completed_slices=tuple(completed_records),
        skipped_slices=tuple(skipped_ids),
        failed_slices=failed_ids,
        blocked_slices=blocked_ids,
        paused_slice_id=paused_slice_id,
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
        restore_design_snapshot_if_present(worktree.worktree_path, slice_state)
        healed_state = bind_worktree_to_slice(slice_state, worktree, SliceStatus.DESIGN_APPROVED)
        save_slice_checkpoint(repo_root, run_id, healed_state)
        return healed_state, worktree

    emit_event(
        on_event,
        f"Warning: Recovering interrupted build for '{slice_id}' on a clean worktree from {run_branch}.",
    )
    worktree = recreate_clean_worktree(repo_root, run_id, run_branch, slice_state)
    restore_design_snapshot_if_present(worktree.worktree_path, slice_state)
    healed_state = bind_worktree_to_slice(slice_state, worktree, SliceStatus.BUILDING)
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


def handle_build_interrupt_loop(
    repo_root: Path,
    run_id: str,
    run_branch: str,
    agent_cmd: str,
    slice_state: SliceState,
    slice_index: int,
    total_slices: int,
    ordered_slice_ids: list[str],
    slice_map: dict[str, SliceState],
    deferred_slice_ids: set[str],
    on_build_interrupt: Callable[[BuildInterruptContext], BuildDecision],
    on_event: Callable[[str], None] | None,
) -> tuple[str, SliceState]:
    current_state = slice_state

    while True:
        blocked_downstream = compute_blocked_downstream_ids(
            current_state.slice_id,
            ordered_slice_ids,
            slice_map,
        )
        failure_summary = format_slice_error(current_state.error_code, current_state.error_message)
        if failure_summary is None:
            failure_summary = "Unknown build failure."

        interrupt_context = BuildInterruptContext(
            run_id=run_id,
            run_branch=run_branch,
            slice_id=current_state.slice_id,
            slice_index=slice_index,
            total_slices=total_slices,
            build_attempts=current_state.build_attempts,
            failure_summary=failure_summary,
            blocked_downstream=blocked_downstream,
        )
        decision = on_build_interrupt(interrupt_context)

        if decision.action == BuildDecisionAction.RETRY:
            retry_worktree = recreate_clean_worktree(repo_root, run_id, run_branch, current_state)
            restore_design_snapshot_if_present(retry_worktree.worktree_path, current_state)
            retrying_state = bind_worktree_to_slice(current_state, retry_worktree, SliceStatus.BUILDING)
            after_retry = execute_build_with_retry(
                repo_root=repo_root,
                run_id=run_id,
                run_branch=run_branch,
                agent_cmd=agent_cmd,
                slice_state=retrying_state,
                worktree=retry_worktree,
                slice_index=slice_index,
                total_slices=total_slices,
                allow_auto_retry=False,
                increment_first_attempt=True,
                initial_failure_summary=failure_summary,
                on_event=on_event,
            )
            slice_map[after_retry.slice_id] = after_retry
            if after_retry.status == SliceStatus.COMPLETED:
                return "continue", after_retry
            current_state = after_retry
            continue

        if decision.action == BuildDecisionAction.SKIP:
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
            remaining_slices = collect_remaining_non_terminal_slices(
                current_state.slice_id,
                ordered_slice_ids,
                slice_map,
            )
            emit_skip_dependency_warnings(current_state.slice_id, remaining_slices, on_event)
            return "continue", skipped_state

        if decision.action == BuildDecisionAction.DEFER:
            deferred_slice_ids.add(current_state.slice_id)
            if len(blocked_downstream) > 0:
                downstream_text = ", ".join(blocked_downstream)
            else:
                downstream_text = "none"
            emit_event(
                on_event,
                f"[{slice_index}/{total_slices}] {current_state.slice_id}: suspended (failed); "
                f"downstream blocked: {downstream_text}. Continuing independent slices...",
            )
            return "continue", current_state

        if decision.action == BuildDecisionAction.ABORT:
            return "abort", current_state

        return "quit", current_state


def execute_build_with_retry(
    repo_root: Path,
    run_id: str,
    run_branch: str,
    agent_cmd: str,
    slice_state: SliceState,
    worktree: SliceWorktree,
    slice_index: int,
    total_slices: int,
    allow_auto_retry: bool,
    increment_first_attempt: bool,
    initial_failure_summary: str | None,
    on_event: Callable[[str], None] | None,
) -> SliceState:
    slice_id = slice_state.slice_id
    required_artifacts = build_required_artifact_paths(slice_id)
    current_state = slice_state
    current_worktree = worktree
    current_failure_summary = initial_failure_summary
    should_increment = increment_first_attempt

    while True:
        if should_increment:
            attempt_number = current_state.build_attempts + 1
        else:
            attempt_number = current_state.build_attempts

        building_state = bind_worktree_to_slice(current_state, current_worktree, SliceStatus.BUILDING)
        building_state = replace(building_state, build_attempts=attempt_number)
        save_slice_checkpoint(repo_root, run_id, building_state)

        build_invocation = AgentInvocation(
            phase=AgentPhase.BUILD,
            slice_id=slice_id,
            worktree_path=current_worktree.worktree_path,
            run_branch=run_branch,
            repo_root=repo_root,
            failure_summary=current_failure_summary,
        )

        try:
            run_headless_agent(agent_cmd, build_invocation)
            verify_build_artifacts(current_worktree.worktree_path, slice_id)
        except AgentContractError as error:
            cleanup_slice_worktree(repo_root, current_worktree)
            formatted_error = format_slice_error(error.code, error.message)
            if allow_auto_retry and attempt_number < MAX_AUTO_BUILD_ATTEMPTS:
                emit_event(
                    on_event,
                    f"[{slice_index}/{total_slices}] {slice_id}: "
                    f"build -> failed (attempt {attempt_number}: {formatted_error}) — "
                    "retrying once with failure summary...",
                )
                pending_retry_state = replace(
                    building_state,
                    worktree_path=None,
                    slice_branch=None,
                    base_commit=None,
                    error_code=error.code,
                    error_message=error.message,
                )
                save_slice_checkpoint(repo_root, run_id, pending_retry_state)
                current_worktree = recreate_clean_worktree(
                    repo_root,
                    run_id,
                    run_branch,
                    pending_retry_state,
                )
                restore_design_snapshot_if_present(current_worktree.worktree_path, pending_retry_state)
                current_state = pending_retry_state
                current_failure_summary = formatted_error
                should_increment = True
                continue

            emit_event(
                on_event,
                f"[{slice_index}/{total_slices}] {slice_id}: "
                f"build -> failed (attempt {attempt_number}: {formatted_error})",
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
            return failed_state

        try:
            merged_commit = commit_and_merge_slice(
                repo_root,
                run_branch,
                current_worktree,
                required_artifacts,
            )
        except GitOperationError as error:
            formatted_error = format_slice_error(error.code, error.message)
            emit_event(
                on_event,
                f"[{slice_index}/{total_slices}] {slice_id}: "
                f"build -> failed (attempt {attempt_number}: {formatted_error})",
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
            return failed_state
        finally:
            cleanup_slice_worktree(repo_root, current_worktree)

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
            f"design -> approved | build -> ok (attempt {attempt_number}) | merged into {run_branch}",
        )
        return completed_state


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


def collect_remaining_non_terminal_slices(
    current_slice_id: str,
    ordered_slice_ids: list[str],
    slice_map: dict[str, SliceState],
) -> tuple[SliceState, ...]:
    remaining: list[SliceState] = []
    for slice_id in ordered_slice_ids:
        if slice_id == current_slice_id:
            continue
        slice_state = slice_map[slice_id]
        if slice_state.status not in TERMINAL_SLICE_STATUSES:
            remaining.append(slice_state)
    return tuple(remaining)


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


def restore_design_snapshot_if_present(worktree_path: Path, slice_state: SliceState) -> None:
    if slice_state.design_snapshot is not None and slice_state.design_snapshot.strip() != "":
        write_design_snapshot(worktree_path, slice_state.slice_id, slice_state.design_snapshot)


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
