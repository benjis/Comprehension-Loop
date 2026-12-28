from __future__ import annotations

import os
import secrets
import threading
from collections import deque
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path

from cw_loop.agent import (
    AGENT_CMD_ENV_VAR,
    AgentContractError,
    AgentInvocation,
    AgentPhase,
    collect_reverification_test_commands,
    extract_design_summary,
    resolve_agent_command,
    run_headless_agent,
    run_slice_verification_tests,
    verify_build_artifacts,
    verify_design_artifacts,
)
from cw_loop.blast_radius import (
    BlastRadiusConflict,
    UNKNOWN_BOUNDARY_MARKER,
    parse_blast_radius,
    partition_build_waves,
)
from cw_loop.checkpoint import (
    RunState,
    RunStatus,
    SliceState,
    SliceStatus,
    acquire_run_lock,
    create_run_checkpoint,
    load_run_checkpoint,
    resolve_slice_log_path,
    save_run_status,
    save_slice_checkpoint,
)
from cw_loop.git_ops import (
    GitOperationError,
    MergeConflictContext,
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
MAX_PARALLEL_WORKERS = 4
ACTIVE_WORKTREE_STATUSES = frozenset(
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
    log_path: Path | None = None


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
    log_path: Path | None = None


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


@dataclass(frozen=True)
class PreparedBuildItem:
    slice_state: SliceState
    worktree: SliceWorktree
    slice_index: int
    is_resumed_building: bool
    initial_failure_summary: str | None


def run_loop(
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
    merge_lock = threading.Lock()
    git_lock = threading.Lock()
    event_lock = threading.Lock()

    while True:
        awaiting_slices = collect_slices_by_status(
            ordered_slice_ids,
            slice_map,
            frozenset({SliceStatus.AWAITING_DESIGN_APPROVAL}),
        )
        if len(awaiting_slices) > 0:
            for awaiting_slice in awaiting_slices:
                slice_index = slice_position_by_id[awaiting_slice.slice_id]
                healed_slice, worktree = ensure_awaiting_design_worktree(
                    repo_root=repo_root,
                    run_id=run_id,
                    run_branch=run_branch,
                    agent_cmd=agent_cmd,
                    slice_state=awaiting_slice,
                    slice_index=slice_index,
                    total_slices=total_slices,
                    git_lock=git_lock,
                    event_lock=event_lock,
                    on_event=on_event,
                )
                slice_map[healed_slice.slice_id] = healed_slice
                if healed_slice.status != SliceStatus.AWAITING_DESIGN_APPROVAL:
                    continue

                remaining_slices = collect_remaining_non_terminal_slices(
                    healed_slice.slice_id,
                    ordered_slice_ids,
                    slice_map,
                )
                interrupt_outcome, updated_slice = handle_design_interrupt_loop(
                    repo_root=repo_root,
                    run_id=run_id,
                    run_branch=run_branch,
                    agent_cmd=agent_cmd,
                    slice_state=healed_slice,
                    worktree=worktree,
                    slice_index=slice_index,
                    total_slices=total_slices,
                    remaining_slices=remaining_slices,
                    on_design_interrupt=on_design_interrupt,
                    on_event=on_event,
                )
                slice_map[updated_slice.slice_id] = updated_slice
                if interrupt_outcome == DesignDecisionAction.QUIT:
                    save_run_status(repo_root, run_id, RunStatus.PAUSED)
                    return build_run_result(
                        run_id=run_id,
                        run_branch=run_branch,
                        status=RunStatus.PAUSED,
                        ordered_slice_ids=ordered_slice_ids,
                        slice_map=slice_map,
                        paused_slice_id=updated_slice.slice_id,
                    )
                if interrupt_outcome == DesignDecisionAction.ABORT:
                    cleanup_all_active_worktrees(repo_root, run_id, ordered_slice_ids, slice_map, git_lock)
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

        ready_build_slices = collect_slices_by_status(
            ordered_slice_ids,
            slice_map,
            frozenset({SliceStatus.DESIGN_APPROVED, SliceStatus.BUILDING}),
        )
        if len(ready_build_slices) > 0:
            wave_exit_result = execute_scheduled_build_waves(
                repo_root=repo_root,
                run_id=run_id,
                run_branch=run_branch,
                agent_cmd=agent_cmd,
                ready_build_slices=ready_build_slices,
                ordered_slice_ids=ordered_slice_ids,
                slice_map=slice_map,
                slice_position_by_id=slice_position_by_id,
                total_slices=total_slices,
                deferred_slice_ids=deferred_slice_ids,
                merge_lock=merge_lock,
                git_lock=git_lock,
                event_lock=event_lock,
                on_build_interrupt=on_build_interrupt,
                on_event=on_event,
            )
            if wave_exit_result is not None:
                return wave_exit_result
            continue

        undeferred_failed = collect_undeferred_failed_slices(
            ordered_slice_ids,
            slice_map,
            deferred_slice_ids,
        )
        if len(undeferred_failed) > 0:
            for failed_slice in undeferred_failed:
                slice_index = slice_position_by_id[failed_slice.slice_id]
                outcome, updated_failed = handle_build_interrupt_loop(
                    repo_root=repo_root,
                    run_id=run_id,
                    run_branch=run_branch,
                    agent_cmd=agent_cmd,
                    slice_state=failed_slice,
                    slice_index=slice_index,
                    total_slices=total_slices,
                    ordered_slice_ids=ordered_slice_ids,
                    slice_map=slice_map,
                    deferred_slice_ids=deferred_slice_ids,
                    merge_lock=merge_lock,
                    git_lock=git_lock,
                    event_lock=event_lock,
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
                    cleanup_all_active_worktrees(repo_root, run_id, ordered_slice_ids, slice_map, git_lock)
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

        design_batch = select_ready_design_batch(ordered_slice_ids, slice_map)
        if len(design_batch) > 0:
            execute_design_batch(
                repo_root=repo_root,
                run_id=run_id,
                run_branch=run_branch,
                agent_cmd=agent_cmd,
                design_batch=design_batch,
                slice_map=slice_map,
                slice_position_by_id=slice_position_by_id,
                total_slices=total_slices,
                git_lock=git_lock,
                event_lock=event_lock,
                on_event=on_event,
            )
            continue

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


def execute_design_batch(
    repo_root: Path,
    run_id: str,
    run_branch: str,
    agent_cmd: str,
    design_batch: tuple[SliceState, ...],
    slice_map: dict[str, SliceState],
    slice_position_by_id: dict[str, int],
    total_slices: int,
    git_lock: threading.Lock,
    event_lock: threading.Lock,
    on_event: Callable[[str], None] | None,
) -> None:
    if len(design_batch) > 1:
        batch_ids = ", ".join(slice_state.slice_id for slice_state in design_batch)
        emit_event_locked(
            on_event,
            event_lock,
            f"Dispatching parallel design batch ({len(design_batch)} slices): {batch_ids}",
        )

    if len(design_batch) == 1:
        single_slice = design_batch[0]
        updated_slice = prepare_and_design_slice(
            repo_root=repo_root,
            run_id=run_id,
            run_branch=run_branch,
            agent_cmd=agent_cmd,
            slice_state=single_slice,
            slice_index=slice_position_by_id[single_slice.slice_id],
            total_slices=total_slices,
            git_lock=git_lock,
            event_lock=event_lock,
            on_event=on_event,
        )
        slice_map[updated_slice.slice_id] = updated_slice
        return

    worker_count = min(MAX_PARALLEL_WORKERS, len(design_batch))
    futures: list[Future[SliceState]] = []
    with ThreadPoolExecutor(max_workers=worker_count) as executor:
        for batch_slice in design_batch:
            future = executor.submit(
                prepare_and_design_slice,
                repo_root,
                run_id,
                run_branch,
                agent_cmd,
                batch_slice,
                slice_position_by_id[batch_slice.slice_id],
                total_slices,
                git_lock,
                event_lock,
                on_event,
            )
            futures.append(future)

    first_error: BaseException | None = None
    for future in futures:
        try:
            finished_slice = future.result()
        except BaseException as error:
            if first_error is None:
                first_error = error
            continue
        slice_map[finished_slice.slice_id] = finished_slice

    if first_error is not None:
        raise first_error


def execute_scheduled_build_waves(
    repo_root: Path,
    run_id: str,
    run_branch: str,
    agent_cmd: str,
    ready_build_slices: tuple[SliceState, ...],
    ordered_slice_ids: list[str],
    slice_map: dict[str, SliceState],
    slice_position_by_id: dict[str, int],
    total_slices: int,
    deferred_slice_ids: set[str],
    merge_lock: threading.Lock,
    git_lock: threading.Lock,
    event_lock: threading.Lock,
    on_build_interrupt: Callable[[BuildInterruptContext], BuildDecision],
    on_event: Callable[[str], None] | None,
) -> RunResult | None:
    blast_radius_by_slice: dict[str, frozenset[str] | None] = {}
    ordered_build_ids: list[str] = []
    for build_slice in ready_build_slices:
        ordered_build_ids.append(build_slice.slice_id)
        design_markdown = read_design_markdown_for_slice(build_slice)
        blast_radius_by_slice[build_slice.slice_id] = parse_blast_radius(
            design_markdown,
            slice_id=build_slice.slice_id,
        )

    schedule = partition_build_waves(tuple(ordered_build_ids), blast_radius_by_slice)
    emit_blast_radius_conflict_notices(schedule.conflicts, event_lock, on_event)

    for wave_slice_ids in schedule.waves:
        if len(wave_slice_ids) > 1:
            joined_wave_ids = ", ".join(wave_slice_ids)
            emit_event_locked(
                on_event,
                event_lock,
                f"Dispatching parallel build wave ({len(wave_slice_ids)} slices): {joined_wave_ids}",
            )

        prepared_items: list[PreparedBuildItem] = []
        current_run_head = resolve_branch_commit(repo_root, run_branch)
        for slice_id in wave_slice_ids:
            current_state = slice_map[slice_id]
            prepared = prepare_build_item(
                repo_root=repo_root,
                run_id=run_id,
                run_branch=run_branch,
                slice_state=current_state,
                slice_index=slice_position_by_id[slice_id],
                current_run_head=current_run_head,
                git_lock=git_lock,
                event_lock=event_lock,
                on_event=on_event,
            )
            slice_map[prepared.slice_state.slice_id] = prepared.slice_state
            prepared_items.append(prepared)

        run_build_wave_workers(
            repo_root=repo_root,
            run_id=run_id,
            run_branch=run_branch,
            agent_cmd=agent_cmd,
            prepared_items=prepared_items,
            slice_map=slice_map,
            total_slices=total_slices,
            merge_lock=merge_lock,
            git_lock=git_lock,
            event_lock=event_lock,
            on_event=on_event,
        )

        failed_wave_ids: list[str] = []
        for slice_id in wave_slice_ids:
            if slice_map[slice_id].status == SliceStatus.FAILED:
                failed_wave_ids.append(slice_id)

        for failed_id in failed_wave_ids:
            failed_state = slice_map[failed_id]
            slice_index = slice_position_by_id[failed_id]
            outcome, resolved_slice = handle_build_interrupt_loop(
                repo_root=repo_root,
                run_id=run_id,
                run_branch=run_branch,
                agent_cmd=agent_cmd,
                slice_state=failed_state,
                slice_index=slice_index,
                total_slices=total_slices,
                ordered_slice_ids=ordered_slice_ids,
                slice_map=slice_map,
                deferred_slice_ids=deferred_slice_ids,
                merge_lock=merge_lock,
                git_lock=git_lock,
                event_lock=event_lock,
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
                cleanup_all_active_worktrees(repo_root, run_id, ordered_slice_ids, slice_map, git_lock)
                save_run_status(repo_root, run_id, RunStatus.ABORTED)
                return build_run_result(
                    run_id=run_id,
                    run_branch=run_branch,
                    status=RunStatus.ABORTED,
                    ordered_slice_ids=ordered_slice_ids,
                    slice_map=slice_map,
                    paused_slice_id=None,
                )

    return None


def run_build_wave_workers(
    repo_root: Path,
    run_id: str,
    run_branch: str,
    agent_cmd: str,
    prepared_items: list[PreparedBuildItem],
    slice_map: dict[str, SliceState],
    total_slices: int,
    merge_lock: threading.Lock,
    git_lock: threading.Lock,
    event_lock: threading.Lock,
    on_event: Callable[[str], None] | None,
) -> None:
    if len(prepared_items) == 1:
        item = prepared_items[0]
        finished = execute_build_with_retry(
            repo_root=repo_root,
            run_id=run_id,
            run_branch=run_branch,
            agent_cmd=agent_cmd,
            slice_state=item.slice_state,
            worktree=item.worktree,
            slice_index=item.slice_index,
            total_slices=total_slices,
            allow_auto_retry=True,
            increment_first_attempt=(not item.is_resumed_building),
            initial_failure_summary=item.initial_failure_summary,
            merge_lock=merge_lock,
            git_lock=git_lock,
            event_lock=event_lock,
            on_event=on_event,
        )
        slice_map[finished.slice_id] = finished
        return

    worker_count = min(MAX_PARALLEL_WORKERS, len(prepared_items))
    futures: list[Future[SliceState]] = []
    with ThreadPoolExecutor(max_workers=worker_count) as executor:
        for item in prepared_items:
            future = executor.submit(
                execute_build_with_retry,
                repo_root,
                run_id,
                run_branch,
                agent_cmd,
                item.slice_state,
                item.worktree,
                item.slice_index,
                total_slices,
                True,
                not item.is_resumed_building,
                item.initial_failure_summary,
                merge_lock,
                git_lock,
                event_lock,
                on_event,
            )
            futures.append(future)

    first_error: BaseException | None = None
    for future in futures:
        try:
            finished_slice = future.result()
        except BaseException as error:
            if first_error is None:
                first_error = error
            continue
        slice_map[finished_slice.slice_id] = finished_slice

    if first_error is not None:
        raise first_error


def prepare_and_design_slice(
    repo_root: Path,
    run_id: str,
    run_branch: str,
    agent_cmd: str,
    slice_state: SliceState,
    slice_index: int,
    total_slices: int,
    git_lock: threading.Lock,
    event_lock: threading.Lock,
    on_event: Callable[[str], None] | None,
) -> SliceState:
    if slice_state.status == SliceStatus.PENDING:
        with git_lock:
            worktree = create_slice_worktree(repo_root, run_id, run_branch, slice_state.slice_id)
        designing_state = bind_worktree_to_slice(slice_state, worktree, SliceStatus.DESIGNING)
        save_slice_checkpoint(repo_root, run_id, designing_state)
        return run_design_attempt(
            repo_root=repo_root,
            run_id=run_id,
            run_branch=run_branch,
            agent_cmd=agent_cmd,
            slice_state=designing_state,
            worktree=worktree,
            slice_index=slice_index,
            total_slices=total_slices,
            feedback=None,
            event_lock=event_lock,
            on_event=on_event,
        )

    with git_lock:
        worktree = recreate_clean_worktree(repo_root, run_id, run_branch, slice_state)
    designing_state = bind_worktree_to_slice(slice_state, worktree, SliceStatus.DESIGNING)
    save_slice_checkpoint(repo_root, run_id, designing_state)
    return run_design_attempt(
        repo_root=repo_root,
        run_id=run_id,
        run_branch=run_branch,
        agent_cmd=agent_cmd,
        slice_state=designing_state,
        worktree=worktree,
        slice_index=slice_index,
        total_slices=total_slices,
        feedback=slice_state.last_feedback,
        event_lock=event_lock,
        on_event=on_event,
    )


def ensure_awaiting_design_worktree(
    repo_root: Path,
    run_id: str,
    run_branch: str,
    agent_cmd: str,
    slice_state: SliceState,
    slice_index: int,
    total_slices: int,
    git_lock: threading.Lock,
    event_lock: threading.Lock,
    on_event: Callable[[str], None] | None,
) -> tuple[SliceState, SliceWorktree]:
    slice_id = slice_state.slice_id
    existing_worktree = reconstruct_existing_worktree(slice_state)
    if existing_worktree is not None:
        return slice_state, existing_worktree

    emit_event_locked(
        on_event,
        event_lock,
        f"Warning: Temporary worktree for '{slice_id}' was missing; recreating from {run_branch}.",
    )
    with git_lock:
        worktree = recreate_clean_worktree(repo_root, run_id, run_branch, slice_state)

    if slice_state.design_snapshot is not None and slice_state.design_snapshot.strip() != "":
        write_design_snapshot(worktree.worktree_path, slice_id, slice_state.design_snapshot)
        emit_event_locked(
            on_event,
            event_lock,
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
        event_lock=event_lock,
        on_event=on_event,
    )
    return after_design, worktree


def prepare_build_item(
    repo_root: Path,
    run_id: str,
    run_branch: str,
    slice_state: SliceState,
    slice_index: int,
    current_run_head: str,
    git_lock: threading.Lock,
    event_lock: threading.Lock,
    on_event: Callable[[str], None] | None,
) -> PreparedBuildItem:
    slice_id = slice_state.slice_id
    if slice_state.status == SliceStatus.DESIGN_APPROVED:
        existing_worktree = reconstruct_existing_worktree(slice_state)
        if existing_worktree is not None and existing_worktree.base_commit == current_run_head:
            is_design_valid = check_design_valid_quietly(existing_worktree.worktree_path, slice_id)
            if is_design_valid:
                return PreparedBuildItem(
                    slice_state=slice_state,
                    worktree=existing_worktree,
                    slice_index=slice_index,
                    is_resumed_building=False,
                    initial_failure_summary=None,
                )

        emit_event_locked(
            on_event,
            event_lock,
            f"Warning: Recreating worktree for approved slice '{slice_id}' from {run_branch}.",
        )
        with git_lock:
            worktree = recreate_clean_worktree(repo_root, run_id, run_branch, slice_state)
        restore_design_snapshot_if_present(worktree.worktree_path, slice_state)
        healed_state = bind_worktree_to_slice(slice_state, worktree, SliceStatus.DESIGN_APPROVED)
        save_slice_checkpoint(repo_root, run_id, healed_state)
        return PreparedBuildItem(
            slice_state=healed_state,
            worktree=worktree,
            slice_index=slice_index,
            is_resumed_building=False,
            initial_failure_summary=None,
        )

    emit_event_locked(
        on_event,
        event_lock,
        f"Warning: Recovering interrupted build for '{slice_id}' on a clean worktree from {run_branch}.",
    )
    with git_lock:
        worktree = recreate_clean_worktree(repo_root, run_id, run_branch, slice_state)
    restore_design_snapshot_if_present(worktree.worktree_path, slice_state)
    healed_state = bind_worktree_to_slice(slice_state, worktree, SliceStatus.BUILDING)
    save_slice_checkpoint(repo_root, run_id, healed_state)
    initial_failure_summary = format_slice_error(
        healed_state.error_code,
        healed_state.error_message,
    )
    return PreparedBuildItem(
        slice_state=healed_state,
        worktree=worktree,
        slice_index=slice_index,
        is_resumed_building=True,
        initial_failure_summary=initial_failure_summary,
    )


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
    event_lock: threading.Lock,
    on_event: Callable[[str], None] | None,
) -> SliceState:
    next_attempt = slice_state.design_attempts + 1
    effective_log_path = resolve_effective_log_path(repo_root, run_id, slice_state)
    invocation = AgentInvocation(
        phase=AgentPhase.DESIGN,
        slice_id=slice_state.slice_id,
        worktree_path=worktree.worktree_path,
        run_branch=run_branch,
        repo_root=repo_root,
        feedback=feedback,
        log_path=effective_log_path,
    )
    try:
        run_headless_agent(agent_cmd, invocation)
        verify_design_artifacts(worktree.worktree_path, slice_state.slice_id)
    except AgentContractError as error:
        emit_event_locked(
            on_event,
            event_lock,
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
            log_path=str(effective_log_path),
        )
        save_slice_checkpoint(repo_root, run_id, failed_design_state)
        return failed_design_state

    design_snapshot = read_design_file_text(worktree.worktree_path, slice_state.slice_id)
    emit_event_locked(
        on_event,
        event_lock,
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
        log_path=str(effective_log_path),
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
    effective_log_path = resolve_effective_log_path(repo_root, run_id, current_state)
    event_lock = threading.Lock()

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
            log_path=effective_log_path,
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
                event_lock=event_lock,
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
                event_lock=event_lock,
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
            return DesignDecisionAction.ABORT, current_state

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
    merge_lock: threading.Lock,
    git_lock: threading.Lock,
    event_lock: threading.Lock,
    on_build_interrupt: Callable[[BuildInterruptContext], BuildDecision],
    on_event: Callable[[str], None] | None,
) -> tuple[str, SliceState]:
    current_state = slice_state
    effective_log_path = resolve_effective_log_path(repo_root, run_id, current_state)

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
            log_path=effective_log_path,
        )
        decision = on_build_interrupt(interrupt_context)

        if decision.action == BuildDecisionAction.RETRY:
            with git_lock:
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
                merge_lock=merge_lock,
                git_lock=git_lock,
                event_lock=event_lock,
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
    merge_lock: threading.Lock,
    git_lock: threading.Lock,
    event_lock: threading.Lock,
    on_event: Callable[[str], None] | None,
) -> SliceState:
    slice_id = slice_state.slice_id
    required_artifacts = build_required_artifact_paths(slice_id)
    effective_log_path = resolve_effective_log_path(repo_root, run_id, slice_state)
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
        building_state = replace(
            building_state,
            build_attempts=attempt_number,
            log_path=str(effective_log_path),
        )
        save_slice_checkpoint(repo_root, run_id, building_state)

        build_invocation = AgentInvocation(
            phase=AgentPhase.BUILD,
            slice_id=slice_id,
            worktree_path=current_worktree.worktree_path,
            run_branch=run_branch,
            repo_root=repo_root,
            failure_summary=current_failure_summary,
            log_path=effective_log_path,
        )

        try:
            run_headless_agent(agent_cmd, build_invocation)
            verify_build_artifacts(current_worktree.worktree_path, slice_id)
        except AgentContractError as error:
            with git_lock:
                cleanup_slice_worktree(repo_root, current_worktree)
            formatted_error = format_slice_error(error.code, error.message)
            if allow_auto_retry and attempt_number < MAX_AUTO_BUILD_ATTEMPTS:
                emit_event_locked(
                    on_event,
                    event_lock,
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
                with git_lock:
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

            emit_event_locked(
                on_event,
                event_lock,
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

        did_attempt_conflict_resolution = False

        def resolve_conflict_with_agent(conflict_context: MergeConflictContext) -> None:
            nonlocal did_attempt_conflict_resolution
            did_attempt_conflict_resolution = True
            joined_files = ", ".join(conflict_context.conflicted_files)
            emit_event_locked(
                on_event,
                event_lock,
                f"[{slice_index}/{total_slices}] {slice_id}: "
                f"merge conflict detected ({joined_files}) -> resolving with agent...",
            )
            conflict_invocation = AgentInvocation(
                phase=AgentPhase.MERGE_CONFLICT,
                slice_id=slice_id,
                worktree_path=conflict_context.worktree_path,
                run_branch=run_branch,
                repo_root=repo_root,
                log_path=effective_log_path,
                conflict_files=conflict_context.conflicted_files,
                incoming_contexts=conflict_context.incoming_slices,
            )
            run_headless_agent(agent_cmd, conflict_invocation)

        def reverify_merged_slice(conflict_context: MergeConflictContext, _final_head_sha: str) -> None:
            verify_build_artifacts(conflict_context.worktree_path, slice_id)
            incoming_ids: list[str] = []
            for incoming_context in conflict_context.incoming_slices:
                incoming_ids.append(incoming_context.slice_id)
            test_commands = collect_reverification_test_commands(
                repo_root=repo_root,
                slice_head_sha=conflict_context.slice_head_sha,
                slice_id=slice_id,
                current_run_head=conflict_context.current_run_head,
                incoming_slice_ids=tuple(incoming_ids),
            )
            run_slice_verification_tests(
                worktree_path=conflict_context.worktree_path,
                slice_id=slice_id,
                test_commands=test_commands,
                log_path=effective_log_path,
            )

        try:
            with merge_lock:
                merge_outcome = commit_and_merge_slice(
                    repo_root,
                    run_branch,
                    current_worktree,
                    required_artifacts,
                    on_conflict_resolve=resolve_conflict_with_agent,
                    on_conflict_reverify=reverify_merged_slice,
                )
        except (GitOperationError, AgentContractError) as error:
            formatted_error = format_slice_error(error.code, error.message)
            if did_attempt_conflict_resolution:
                emit_event_locked(
                    on_event,
                    event_lock,
                    f"[{slice_index}/{total_slices}] {slice_id}: "
                    f"merge conflict resolution failed ({formatted_error}) -> rolled back merge",
                )
            else:
                emit_event_locked(
                    on_event,
                    event_lock,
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
            with git_lock:
                cleanup_slice_worktree(repo_root, current_worktree)

        completed_state = replace(
            building_state,
            status=SliceStatus.COMPLETED,
            worktree_path=None,
            slice_branch=None,
            base_commit=None,
            merged_commit=merge_outcome.merged_commit,
            error_code=None,
            error_message=None,
            conflict_merged=merge_outcome.conflict_merged,
        )
        save_slice_checkpoint(repo_root, run_id, completed_state)
        if merge_outcome.conflict_merged:
            emit_event_locked(
                on_event,
                event_lock,
                f"[{slice_index}/{total_slices}] {slice_id}: "
                f"conflict resolved & re-verified -> merged into {run_branch}",
            )
        else:
            emit_event_locked(
                on_event,
                event_lock,
                f"[{slice_index}/{total_slices}] {slice_id}: "
                f"design -> approved | build -> ok (attempt {attempt_number}) | merged into {run_branch}",
            )
        return completed_state


def collect_slices_by_status(
    ordered_slice_ids: list[str],
    slice_map: dict[str, SliceState],
    statuses: frozenset[SliceStatus],
) -> tuple[SliceState, ...]:
    matched: list[SliceState] = []
    for slice_id in ordered_slice_ids:
        slice_state = slice_map[slice_id]
        if slice_state.status in statuses:
            matched.append(slice_state)
    return tuple(matched)


def collect_undeferred_failed_slices(
    ordered_slice_ids: list[str],
    slice_map: dict[str, SliceState],
    deferred_slice_ids: set[str],
) -> tuple[SliceState, ...]:
    matched: list[SliceState] = []
    for slice_id in ordered_slice_ids:
        slice_state = slice_map[slice_id]
        if slice_state.status == SliceStatus.FAILED and slice_id not in deferred_slice_ids:
            matched.append(slice_state)
    return tuple(matched)


def select_ready_design_batch(
    ordered_slice_ids: list[str],
    slice_map: dict[str, SliceState],
) -> tuple[SliceState, ...]:
    ready: list[SliceState] = []
    for slice_id in ordered_slice_ids:
        slice_state = slice_map[slice_id]
        if slice_state.status == SliceStatus.DESIGNING:
            ready.append(slice_state)
        elif slice_state.status == SliceStatus.PENDING and are_slice_dependencies_satisfied(
            slice_state,
            slice_map,
        ):
            ready.append(slice_state)

        if len(ready) >= MAX_PARALLEL_WORKERS:
            break
    return tuple(ready)


def cleanup_all_active_worktrees(
    repo_root: Path,
    run_id: str,
    ordered_slice_ids: list[str],
    slice_map: dict[str, SliceState],
    git_lock: threading.Lock,
) -> None:
    for slice_id in ordered_slice_ids:
        slice_state = slice_map[slice_id]
        has_worktree_ref = (
            slice_state.worktree_path is not None
            or slice_state.slice_branch is not None
            or slice_state.status in ACTIVE_WORKTREE_STATUSES
        )
        if not has_worktree_ref:
            continue
        if slice_state.worktree_path is not None:
            worktree_path: Path | None = Path(slice_state.worktree_path)
        else:
            worktree_path = None
        with git_lock:
            prune_stale_worktree_state(repo_root, worktree_path, slice_state.slice_branch)
        cleared_state = replace(
            slice_state,
            worktree_path=None,
            slice_branch=None,
            base_commit=None,
        )
        slice_map[slice_id] = cleared_state
        save_slice_checkpoint(repo_root, run_id, cleared_state)


def read_design_markdown_for_slice(slice_state: SliceState) -> str:
    if slice_state.worktree_path is not None:
        design_path = Path(slice_state.worktree_path) / ".cw" / "slices" / slice_state.slice_id / "design.md"
        if design_path.is_file():
            try:
                return design_path.read_text(encoding="utf-8")
            except OSError:
                pass
    if slice_state.design_snapshot is not None:
        return slice_state.design_snapshot
    return ""


def emit_blast_radius_conflict_notices(
    conflicts: tuple[BlastRadiusConflict, ...],
    event_lock: threading.Lock,
    on_event: Callable[[str], None] | None,
) -> None:
    for conflict in conflicts:
        if conflict.overlapping_paths == (UNKNOWN_BOUNDARY_MARKER,):
            emit_event_locked(
                on_event,
                event_lock,
                f"Blast Radius unknown between {conflict.first_slice_id} <-> {conflict.second_slice_id}; "
                "downgrading overlapping slices to serial build & merge.",
            )
        else:
            joined_paths = ", ".join(conflict.overlapping_paths)
            emit_event_locked(
                on_event,
                event_lock,
                f"Blast Radius overlap detected: {conflict.first_slice_id} <-> {conflict.second_slice_id} "
                f"({joined_paths}); downgrading overlapping slices to serial build & merge.",
            )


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


def resolve_effective_log_path(repo_root: Path, run_id: str, slice_state: SliceState) -> Path:
    if slice_state.log_path is not None and slice_state.log_path.strip() != "":
        return Path(slice_state.log_path)
    return resolve_slice_log_path(repo_root, run_id, slice_state.slice_id)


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


def emit_event_locked(
    callback: Callable[[str], None] | None,
    event_lock: threading.Lock,
    message: str,
) -> None:
    if callback is None:
        return
    with event_lock:
        callback(message)
