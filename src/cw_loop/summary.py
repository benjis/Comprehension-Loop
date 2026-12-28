from __future__ import annotations

import json
import re
from collections import deque
from dataclasses import dataclass
from pathlib import Path

from cw_loop.checkpoint import (
    RunState,
    RunStatus,
    SliceState,
    SliceStatus,
    is_run_currently_locked,
    load_run_state_readonly,
    resolve_slice_log_path,
)
from cw_loop.git_ops import (
    GitOperationError,
    read_text_file_from_commit,
    resolve_branch_commit,
)

SUPPORTED_TRACE_SCHEMA_VERSION = 1
HIGH_FAN_IN_THRESHOLD = 2
MAX_HIGH_FAN_IN_HOTSPOTS = 3
NON_TERMINAL_RUN_STATUSES = frozenset({RunStatus.RUNNING, RunStatus.PAUSED})
SUMMARY_RUN_STATUSES = frozenset({RunStatus.COMPLETED, RunStatus.ABORTED})
TERMINAL_SLICE_STATUSES = frozenset({SliceStatus.COMPLETED, SliceStatus.SKIPPED})
REQUIREMENT_TO_DESIGN_RELATIONS = frozenset({"realized_by", "bounded_by", "constrained_by"})
DESIGN_TO_CODE_RELATION = "implemented_by"
BUILD_DELTA_ORIGIN = "build-delta"
BLOCKED_DISPLAY_STATUS = "blocked"

STRUCTURAL_DELTA_HEADING_PATTERN = re.compile(r"^##\s+(?:Structural Delta|结构偏差)\s*$", re.IGNORECASE)
LEVEL_TWO_HEADING_PATTERN = re.compile(r"^##\s+")
HTML_COMMENT_PATTERN = re.compile(r"<!--.*?-->", re.DOTALL)
TABLE_SEPARATOR_PATTERN = re.compile(r"^\|?[\s:\-|]+\|?$")
TABLE_HEADER_TOKENS = frozenset(
    {
        "location",
        "delta",
        "impact",
        "reason",
        "file",
        "位置",
        "偏差",
        "偏差说明",
        "影响",
        "影响与理由",
        "理由",
    }
)
NO_DELTA_DECLARATION_PATTERN = re.compile(
    r"^(?:none|n/a|no structural delta|no deviations|无|无偏差)(?:\s*(?:—|-|:|\.).*)?$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class HotspotSymbol:
    anchor: str
    design_count: int
    requirement_count: int


@dataclass(frozen=True)
class PendingInterruptInfo:
    slice_id: str
    interrupt_kind: str
    detail: str
    blocked_downstream: tuple[str, ...]


@dataclass(frozen=True)
class SliceSummaryEntry:
    order_index: int
    slice_id: str
    final_status: str
    conflict_merged: bool
    hotspots: tuple[HotspotSymbol, ...]
    build_delta_ids: tuple[str, ...]
    has_structural_delta: bool
    walkthrough_hint: str | None
    warning: str | None = None


@dataclass(frozen=True)
class RunSummaryReport:
    run_id: str
    run_branch: str
    run_status: RunStatus
    entries: tuple[SliceSummaryEntry, ...]
    highlighted_entries: tuple[SliceSummaryEntry, ...]


@dataclass(frozen=True)
class RunStatusSnapshot:
    run_state: RunState
    is_active_locked: bool
    effective_slice_statuses: dict[str, str]
    pending_interrupts: tuple[PendingInterruptInfo, ...]
    summary_report: RunSummaryReport | None


def inspect_run_status(repo_root: Path, run_id: str | None = None) -> RunStatusSnapshot | None:
    run_state = load_run_state_readonly(repo_root, run_id)
    if run_state is None:
        return None

    is_active_locked = is_run_currently_locked(repo_root, run_state.run_id)
    effective_statuses = compute_effective_slice_statuses(run_state.slices)
    pending_interrupts = collect_pending_interrupts(run_state)

    summary_report: RunSummaryReport | None = None
    if run_state.status in SUMMARY_RUN_STATUSES:
        summary_report = build_run_summary(repo_root, run_state)

    return RunStatusSnapshot(
        run_state=run_state,
        is_active_locked=is_active_locked,
        effective_slice_statuses=effective_statuses,
        pending_interrupts=pending_interrupts,
        summary_report=summary_report,
    )


def build_run_summary(repo_root: Path, run_state: RunState) -> RunSummaryReport:
    effective_statuses = compute_effective_slice_statuses(run_state.slices)
    run_branch_tip = resolve_optional_branch_commit(repo_root, run_state.run_branch)

    entries: list[SliceSummaryEntry] = []
    highlighted: list[SliceSummaryEntry] = []
    for slice_state in run_state.slices:
        display_status = effective_statuses[slice_state.slice_id]
        entry = build_single_slice_summary(
            repo_root=repo_root,
            run_branch=run_state.run_branch,
            run_branch_tip=run_branch_tip,
            slice_state=slice_state,
            display_status=display_status,
        )
        entries.append(entry)
        if has_any_highlight_signal(entry):
            highlighted.append(entry)

    highlighted.sort(key=build_highlight_sort_key)
    return RunSummaryReport(
        run_id=run_state.run_id,
        run_branch=run_state.run_branch,
        run_status=run_state.status,
        entries=tuple(entries),
        highlighted_entries=tuple(highlighted),
    )


def format_run_status(snapshot: RunStatusSnapshot, repo_path: Path, total_recorded_runs: int) -> str:
    run_state = snapshot.run_state
    status_label = format_run_status_label(run_state.status, snapshot.is_active_locked)
    counts = count_effective_statuses(run_state.slices, snapshot.effective_slice_statuses)
    total_count = len(run_state.slices)

    lines: list[str] = [
        f"Run Status: {run_state.run_id}",
        f"Status: {status_label} | Run Branch: {run_state.run_branch}",
        (
            f"Progress: {counts['completed']}/{total_count} completed | "
            f"{counts['skipped']} skipped | {counts['failed']} failed | "
            f"{counts['blocked']} blocked | {counts['pending']} pending"
        ),
    ]
    if run_state.updated_at != "":
        lines.append(f"Updated At: {run_state.updated_at}")

    lines.append("")
    lines.extend(format_status_slice_table(repo_path, run_state, snapshot.effective_slice_statuses))

    if len(snapshot.pending_interrupts) > 0:
        lines.append("")
        lines.append("Pending Interrupts:")
        for interrupt in snapshot.pending_interrupts:
            if len(interrupt.blocked_downstream) > 0:
                blocked_text = ", ".join(interrupt.blocked_downstream)
                lines.append(
                    f"  - {interrupt.slice_id} [{interrupt.interrupt_kind}]: "
                    f"{interrupt.detail} (blocks: {blocked_text})"
                )
            else:
                lines.append(
                    f"  - {interrupt.slice_id} [{interrupt.interrupt_kind}]: {interrupt.detail}"
                )

    should_show_resume = run_state.status in NON_TERMINAL_RUN_STATUSES and not snapshot.is_active_locked
    if should_show_resume:
        lines.append(f"Resume: cw-loop resume --repo {repo_path} {run_state.run_id}")

    if snapshot.summary_report is not None:
        lines.append("")
        lines.append(format_run_summary(snapshot.summary_report))

    if total_recorded_runs > 1:
        lines.append(
            f"({total_recorded_runs} recorded run(s) in this repository. Use --all to list all runs.)"
        )

    return "\n".join(lines)


def format_run_list(
    runs: tuple[RunState, ...],
    repo_root: Path,
    active_run_ids: frozenset[str],
) -> str:
    lines: list[str] = [
        f"Recorded Runs ({repo_root})",
        "-" * 60,
    ]
    if len(runs) == 0:
        lines.append("No recorded runs found for this repository.")
        return "\n".join(lines)

    run_id_width = len("Run ID")
    status_width = len("Status")
    progress_width = len("Progress")
    interrupt_width = len("Interrupts")
    branch_width = len("Run Branch")

    rows: list[tuple[str, str, str, str, str, str]] = []
    for run_state in runs:
        is_active = run_state.run_id in active_run_ids
        status_label = format_run_status_label(run_state.status, is_active)
        completed_count = count_completed_slice_states(run_state.slices)
        progress_label = f"{completed_count}/{len(run_state.slices)} completed"
        interrupt_count = len(collect_pending_interrupts(run_state))
        interrupt_label = f"{interrupt_count} pending"
        if run_state.updated_at != "":
            updated_at = run_state.updated_at
        else:
            updated_at = "-"

        run_id_width = max(run_id_width, len(run_state.run_id))
        status_width = max(status_width, len(status_label))
        progress_width = max(progress_width, len(progress_label))
        interrupt_width = max(interrupt_width, len(interrupt_label))
        branch_width = max(branch_width, len(run_state.run_branch))

        rows.append(
            (
                run_state.run_id,
                status_label,
                progress_label,
                interrupt_label,
                run_state.run_branch,
                updated_at,
            )
        )

    header = (
        f"{'Run ID'.ljust(run_id_width)}  "
        f"{'Status'.ljust(status_width)}  "
        f"{'Progress'.ljust(progress_width)}  "
        f"{'Interrupts'.ljust(interrupt_width)}  "
        f"{'Run Branch'.ljust(branch_width)}  "
        "Updated At"
    )
    lines.append(header)

    for run_id_text, status_text, progress_text, interrupt_text, branch_text, updated_text in rows:
        row_line = (
            f"{run_id_text.ljust(run_id_width)}  "
            f"{status_text.ljust(status_width)}  "
            f"{progress_text.ljust(progress_width)}  "
            f"{interrupt_text.ljust(interrupt_width)}  "
            f"{branch_text.ljust(branch_width)}  "
            f"{updated_text}"
        )
        lines.append(row_line)

    return "\n".join(lines)


def format_run_summary(report: RunSummaryReport) -> str:
    completed_count = 0
    skipped_count = 0
    failed_count = 0
    blocked_count = 0
    for entry in report.entries:
        if entry.final_status == SliceStatus.COMPLETED.value:
            completed_count += 1
        elif entry.final_status == SliceStatus.SKIPPED.value:
            skipped_count += 1
        elif entry.final_status == SliceStatus.FAILED.value:
            failed_count += 1
        elif entry.final_status == BLOCKED_DISPLAY_STATUS:
            blocked_count += 1

    lines: list[str] = [
        "=== Run Summary ===",
        f"Run Branch: {report.run_branch}",
        (
            f"Final Status: {completed_count}/{len(report.entries)} completed | "
            f"{skipped_count} skipped | {failed_count} failed | {blocked_count} blocked"
        ),
        "",
    ]

    slice_width = len("Slice ID")
    status_width = len("Final Status")
    for entry in report.entries:
        slice_width = max(slice_width, len(entry.slice_id))
        status_width = max(status_width, len(entry.final_status))

    lines.append(
        f"{'Order':<6} {'Slice ID'.ljust(slice_width)}  {'Final Status'.ljust(status_width)}  Highlights"
    )
    for entry in report.entries:
        labels = build_highlight_labels(entry)
        if len(labels) > 0:
            highlights_text = ", ".join(labels)
        else:
            highlights_text = "-"
        order_text = str(entry.order_index + 1)
        row_line = (
            f"{order_text:<6} {entry.slice_id.ljust(slice_width)}  "
            f"{entry.final_status.ljust(status_width)}  {highlights_text}"
        )
        lines.append(row_line)

    warnings = [entry for entry in report.entries if entry.warning is not None]
    if len(warnings) > 0:
        lines.append("")
        lines.append("Notes:")
        for entry in warnings:
            lines.append(f"  - {entry.slice_id}: {entry.warning}")

    lines.append("")
    if len(report.highlighted_entries) == 0:
        lines.append("No high-risk signals detected (no hotspots, auto conflict merges, or design drift).")
    else:
        lines.append("Attention Required (Recommended Walkthroughs):")
        for rank, entry in enumerate(report.highlighted_entries, start=1):
            label_text = ", ".join(build_highlight_labels(entry))
            lines.append(f"  {rank}. {entry.slice_id} [{label_text}]")
            if entry.conflict_merged:
                lines.append(
                    "     - Auto conflict merge: resolved code merge conflict and passed mandatory re-verification."
                )
            if len(entry.build_delta_ids) > 0 or entry.has_structural_delta:
                drift_details = format_drift_detail(entry)
                lines.append(f"     - Design drift: {drift_details}")
            if len(entry.hotspots) > 0:
                hotspot_items = [
                    f"{spot.anchor} ({spot.design_count} designs / {spot.requirement_count} reqs)"
                    for spot in entry.hotspots
                ]
                lines.append(f"     - High fan-in hotspots: {', '.join(hotspot_items)}")
            if entry.walkthrough_hint is not None:
                lines.append(f"     - Walkthrough: {entry.walkthrough_hint}")

    lines.append("")
    lines.append(
        f"Next steps: Run Branch '{report.run_branch}' is ready for review "
        "(main branch untouched; not auto-merged)."
    )
    return "\n".join(lines)


def parse_trace_signals(trace_object: object) -> tuple[tuple[HotspotSymbol, ...], tuple[str, ...], str | None]:
    if not isinstance(trace_object, dict):
        return ((), (), "trace.json root must be a JSON object.")

    schema_version = trace_object.get("schemaVersion")
    if schema_version != SUPPORTED_TRACE_SCHEMA_VERSION:
        return ((), (), f"trace.json has unsupported schemaVersion ({schema_version}).")

    raw_nodes = trace_object.get("nodes")
    raw_edges = trace_object.get("edges")
    if raw_nodes is None and raw_edges is None:
        return ((), (), None)
    if not isinstance(raw_nodes, list) or not isinstance(raw_edges, list):
        return ((), (), "trace.json must include nodes and edges arrays.")

    node_by_id: dict[str, dict[str, object]] = {}
    code_nodes_by_anchor: dict[str, list[str]] = {}
    build_delta_ids: list[str] = []
    seen_delta_ids: set[str] = set()

    for raw_node in raw_nodes:
        if not isinstance(raw_node, dict):
            continue
        node_id = raw_node.get("id")
        node_type = raw_node.get("type")
        if not isinstance(node_id, str) or node_id.strip() == "":
            continue
        cleaned_id = node_id.strip()
        if cleaned_id in node_by_id:
            continue
        node_by_id[cleaned_id] = raw_node

        if node_type == "code":
            raw_anchor = raw_node.get("anchor")
            if isinstance(raw_anchor, str) and raw_anchor.strip() != "":
                anchor_text = raw_anchor.strip()
                if anchor_text not in code_nodes_by_anchor:
                    code_nodes_by_anchor[anchor_text] = []
                code_nodes_by_anchor[anchor_text].append(cleaned_id)
        elif node_type == "design":
            raw_origin = raw_node.get("origin")
            if raw_origin == BUILD_DELTA_ORIGIN and cleaned_id not in seen_delta_ids:
                seen_delta_ids.add(cleaned_id)
                build_delta_ids.append(cleaned_id)

    design_to_requirements: dict[str, set[str]] = {}
    code_to_designs: dict[str, set[str]] = {}
    for raw_edge in raw_edges:
        if not isinstance(raw_edge, dict):
            continue
        source_id = raw_edge.get("from")
        target_id = raw_edge.get("to")
        relation = raw_edge.get("relation")
        if not isinstance(source_id, str) or not isinstance(target_id, str) or not isinstance(relation, str):
            continue
        source_node = node_by_id.get(source_id.strip())
        target_node = node_by_id.get(target_id.strip())
        if source_node is None or target_node is None:
            continue
        source_type = source_node.get("type")
        target_type = target_node.get("type")
        cleaned_source = source_id.strip()
        cleaned_target = target_id.strip()

        if (
            source_type == "requirement"
            and target_type == "design"
            and relation in REQUIREMENT_TO_DESIGN_RELATIONS
        ):
            if cleaned_target not in design_to_requirements:
                design_to_requirements[cleaned_target] = set()
            design_to_requirements[cleaned_target].add(cleaned_source)
        elif (
            source_type == "design"
            and target_type == "code"
            and relation == DESIGN_TO_CODE_RELATION
        ):
            if cleaned_target not in code_to_designs:
                code_to_designs[cleaned_target] = set()
            code_to_designs[cleaned_target].add(cleaned_source)

    hotspots: list[HotspotSymbol] = []
    for anchor_text, code_ids in code_nodes_by_anchor.items():
        linked_designs: set[str] = set()
        for code_id in code_ids:
            for design_id in code_to_designs.get(code_id, set()):
                linked_designs.add(design_id)

        linked_requirements: set[str] = set()
        for design_id in linked_designs:
            for req_id in design_to_requirements.get(design_id, set()):
                linked_requirements.add(req_id)

        design_count = len(linked_designs)
        requirement_count = len(linked_requirements)
        if design_count >= HIGH_FAN_IN_THRESHOLD or requirement_count >= HIGH_FAN_IN_THRESHOLD:
            hotspots.append(
                HotspotSymbol(
                    anchor=anchor_text,
                    design_count=design_count,
                    requirement_count=requirement_count,
                )
            )

    hotspots.sort(key=lambda item: (-item.design_count, -item.requirement_count, item.anchor))
    top_hotspots = tuple(hotspots[:MAX_HIGH_FAN_IN_HOTSPOTS])
    return (top_hotspots, tuple(build_delta_ids), None)


def has_substantive_structural_delta(build_design_markdown: str) -> bool:
    if build_design_markdown.strip() == "":
        return False

    lines = build_design_markdown.splitlines()
    start_index: int | None = None
    for index, raw_line in enumerate(lines):
        if STRUCTURAL_DELTA_HEADING_PATTERN.match(raw_line.strip()) is not None:
            start_index = index + 1
            break

    if start_index is None:
        return False

    section_lines: list[str] = []
    for raw_line in lines[start_index:]:
        if LEVEL_TWO_HEADING_PATTERN.match(raw_line.strip()) is not None:
            break
        section_lines.append(raw_line)

    cleaned_section = HTML_COMMENT_PATTERN.sub("", "\n".join(section_lines))
    for raw_line in cleaned_section.splitlines():
        stripped = raw_line.strip()
        if stripped == "":
            continue
        if is_table_separator_line(stripped):
            continue
        if is_table_header_line(stripped):
            continue
        if is_no_delta_line(stripped):
            continue
        return True
    return False


def build_single_slice_summary(
    repo_root: Path,
    run_branch: str,
    run_branch_tip: str | None,
    slice_state: SliceState,
    display_status: str,
) -> SliceSummaryEntry:
    if slice_state.status != SliceStatus.COMPLETED:
        return SliceSummaryEntry(
            order_index=slice_state.order_index,
            slice_id=slice_state.slice_id,
            final_status=display_status,
            conflict_merged=False,
            hotspots=(),
            build_delta_ids=(),
            has_structural_delta=False,
            walkthrough_hint=None,
            warning=None,
        )

    if run_branch_tip is not None:
        commit_ref = run_branch_tip
    else:
        commit_ref = slice_state.merged_commit
    if commit_ref is None:
        warning_text = "No Run Branch or merged commit available to inspect CW artifacts."
        walkthrough_hint = build_walkthrough_hint(run_branch, slice_state.slice_id)
        return SliceSummaryEntry(
            order_index=slice_state.order_index,
            slice_id=slice_state.slice_id,
            final_status=display_status,
            conflict_merged=slice_state.conflict_merged,
            hotspots=(),
            build_delta_ids=(),
            has_structural_delta=False,
            walkthrough_hint=walkthrough_hint,
            warning=warning_text,
        )

    trace_path = f".cw/slices/{slice_state.slice_id}/trace.json"
    raw_trace_text = read_text_file_from_commit(repo_root, commit_ref, trace_path)
    hotspots: tuple[HotspotSymbol, ...] = ()
    build_delta_ids: tuple[str, ...] = ()
    warning_text: str | None = None

    if raw_trace_text.strip() == "":
        warning_text = "trace.json missing in commit tree; skipped hotspot and build-delta checks."
    else:
        try:
            parsed_trace = json.loads(raw_trace_text)
        except json.JSONDecodeError as error:
            warning_text = f"trace.json is malformed JSON ({error.msg}); skipped hotspot and build-delta checks."
        else:
            hotspots, build_delta_ids, warning_text = parse_trace_signals(parsed_trace)

    build_design_path = f".cw/slices/{slice_state.slice_id}/build-design.md"
    build_design_text = read_text_file_from_commit(repo_root, commit_ref, build_design_path)
    has_structural_delta = has_substantive_structural_delta(build_design_text)

    walkthrough_hint = build_walkthrough_hint(run_branch, slice_state.slice_id)
    return SliceSummaryEntry(
        order_index=slice_state.order_index,
        slice_id=slice_state.slice_id,
        final_status=display_status,
        conflict_merged=slice_state.conflict_merged,
        hotspots=hotspots,
        build_delta_ids=build_delta_ids,
        has_structural_delta=has_structural_delta,
        walkthrough_hint=walkthrough_hint,
        warning=warning_text,
    )


def compute_effective_slice_statuses(slices: tuple[SliceState, ...]) -> dict[str, str]:
    failed_ids = {s.slice_id for s in slices if s.status == SliceStatus.FAILED}
    dependents_by_id: dict[str, list[str]] = {s.slice_id: [] for s in slices}
    for slice_state in slices:
        for dependency_id in slice_state.blocked_by:
            if dependency_id in dependents_by_id:
                dependents_by_id[dependency_id].append(slice_state.slice_id)

    blocked_ids: set[str] = set()
    queue: deque[str] = deque(sorted(failed_ids))
    while len(queue) > 0:
        current_id = queue.popleft()
        for dependent_id in dependents_by_id.get(current_id, []):
            if dependent_id not in blocked_ids:
                blocked_ids.add(dependent_id)
                queue.append(dependent_id)

    effective: dict[str, str] = {}
    for slice_state in slices:
        if slice_state.status == SliceStatus.PENDING and slice_state.slice_id in blocked_ids:
            effective[slice_state.slice_id] = BLOCKED_DISPLAY_STATUS
        else:
            effective[slice_state.slice_id] = slice_state.status.value
    return effective


def collect_pending_interrupts(run_state: RunState) -> tuple[PendingInterruptInfo, ...]:
    if run_state.status not in NON_TERMINAL_RUN_STATUSES:
        return ()

    pending_items: list[PendingInterruptInfo] = []
    for slice_state in run_state.slices:
        if slice_state.status == SliceStatus.AWAITING_DESIGN_APPROVAL:
            if slice_state.worktree_path is not None and slice_state.worktree_path.strip() != "":
                design_path = (
                    Path(slice_state.worktree_path)
                    / ".cw"
                    / "slices"
                    / slice_state.slice_id
                    / "design.md"
                )
                detail_text = f"design ready for review ({design_path})"
            else:
                detail_text = "design ready for review"
            pending_items.append(
                PendingInterruptInfo(
                    slice_id=slice_state.slice_id,
                    interrupt_kind="design approval",
                    detail=detail_text,
                    blocked_downstream=(),
                )
            )
        elif slice_state.status == SliceStatus.FAILED:
            error_parts: list[str] = []
            if slice_state.error_code is not None and slice_state.error_code != "":
                error_parts.append(f"[{slice_state.error_code}]")
            if slice_state.error_message is not None and slice_state.error_message != "":
                error_parts.append(slice_state.error_message)
            if len(error_parts) > 0:
                detail_text = " ".join(error_parts)
            else:
                detail_text = "build or merge failed"
            blocked_downstream = compute_blocked_downstream(slice_state.slice_id, run_state.slices)
            pending_items.append(
                PendingInterruptInfo(
                    slice_id=slice_state.slice_id,
                    interrupt_kind="build/merge failure",
                    detail=detail_text,
                    blocked_downstream=blocked_downstream,
                )
            )
    return tuple(pending_items)


def compute_blocked_downstream(root_slice_id: str, slices: tuple[SliceState, ...]) -> tuple[str, ...]:
    dependents_by_id: dict[str, list[str]] = {s.slice_id: [] for s in slices}
    status_by_id = {s.slice_id: s.status for s in slices}
    for slice_state in slices:
        for dependency_id in slice_state.blocked_by:
            if dependency_id in dependents_by_id:
                dependents_by_id[dependency_id].append(slice_state.slice_id)

    visited: set[str] = set()
    queue: deque[str] = deque([root_slice_id])
    while len(queue) > 0:
        current_id = queue.popleft()
        for dependent_id in dependents_by_id.get(current_id, []):
            if dependent_id in visited:
                continue
            if status_by_id[dependent_id] in TERMINAL_SLICE_STATUSES:
                continue
            visited.add(dependent_id)
            queue.append(dependent_id)

    ordered: list[str] = []
    for slice_state in slices:
        if slice_state.slice_id in visited:
            ordered.append(slice_state.slice_id)
    return tuple(ordered)


def format_status_slice_table(
    repo_path: Path,
    run_state: RunState,
    effective_statuses: dict[str, str],
) -> list[str]:
    slice_width = len("Slice ID")
    status_width = len("Status")
    blocked_width = len("Blocked By")

    rows: list[tuple[str, str, str, str, str]] = []
    for slice_state in run_state.slices:
        status_text = effective_statuses[slice_state.slice_id]
        if len(slice_state.blocked_by) > 0:
            blocked_text = ", ".join(slice_state.blocked_by)
        else:
            blocked_text = "-"
        if slice_state.log_path is not None and slice_state.log_path.strip() != "":
            log_path_text = slice_state.log_path
        else:
            log_path_text = str(resolve_slice_log_path(repo_path, run_state.run_id, slice_state.slice_id))

        slice_width = max(slice_width, len(slice_state.slice_id))
        status_width = max(status_width, len(status_text))
        blocked_width = max(blocked_width, len(blocked_text))
        rows.append((str(slice_state.order_index + 1), slice_state.slice_id, status_text, blocked_text, log_path_text))

    table_lines: list[str] = [
        (
            f"{'Order':<6} {'Slice ID'.ljust(slice_width)}  "
            f"{'Status'.ljust(status_width)}  {'Blocked By'.ljust(blocked_width)}  Log Path"
        )
    ]
    for order_text, slice_id_text, status_text, blocked_text, log_text in rows:
        table_lines.append(
            f"{order_text:<6} {slice_id_text.ljust(slice_width)}  "
            f"{status_text.ljust(status_width)}  {blocked_text.ljust(blocked_width)}  {log_text}"
        )
    return table_lines


def format_run_status_label(status: RunStatus, is_active_locked: bool) -> str:
    if status in NON_TERMINAL_RUN_STATUSES:
        if is_active_locked:
            return f"{status.value} (active)"
        if status == RunStatus.RUNNING:
            return "running (stale - resumable)"
    return status.value


def count_effective_statuses(
    slices: tuple[SliceState, ...],
    effective_statuses: dict[str, str],
) -> dict[str, int]:
    counts = {
        "completed": 0,
        "skipped": 0,
        "failed": 0,
        "blocked": 0,
        "pending": 0,
    }
    for slice_state in slices:
        status_text = effective_statuses[slice_state.slice_id]
        if status_text in counts:
            counts[status_text] += 1
        else:
            counts["pending"] += 1
    return counts


def count_completed_slice_states(slices: tuple[SliceState, ...]) -> int:
    completed = 0
    for slice_state in slices:
        if slice_state.status == SliceStatus.COMPLETED:
            completed += 1
    return completed


def build_highlight_labels(entry: SliceSummaryEntry) -> list[str]:
    labels: list[str] = []
    if len(entry.hotspots) > 0:
        labels.append("hotspot")
    if entry.conflict_merged:
        labels.append("conflict-merged")
    if len(entry.build_delta_ids) > 0 or entry.has_structural_delta:
        labels.append("design-drift")
    return labels


def has_any_highlight_signal(entry: SliceSummaryEntry) -> bool:
    has_hotspot = len(entry.hotspots) > 0
    has_drift = len(entry.build_delta_ids) > 0 or entry.has_structural_delta
    return has_hotspot or entry.conflict_merged or has_drift


def build_highlight_sort_key(entry: SliceSummaryEntry) -> tuple[int, bool, bool, int]:
    has_hotspot = len(entry.hotspots) > 0
    has_drift = len(entry.build_delta_ids) > 0 or entry.has_structural_delta
    signal_count = int(has_hotspot) + int(entry.conflict_merged) + int(has_drift)
    return (-signal_count, not entry.conflict_merged, not has_drift, entry.order_index)


def format_drift_detail(entry: SliceSummaryEntry) -> str:
    parts: list[str] = []
    if len(entry.build_delta_ids) > 0:
        joined_ids = ", ".join(entry.build_delta_ids)
        parts.append(f"{len(entry.build_delta_ids)} build-delta design node(s) ({joined_ids})")
    if entry.has_structural_delta:
        parts.append("structural delta recorded in build-design.md")
    return "; ".join(parts) + "."


def build_walkthrough_hint(run_branch: str, slice_id: str) -> str:
    return (
        f"git checkout {run_branch} && run /cw-walkthrough --slice {slice_id} "
        f"(artifact: .cw/slices/{slice_id}/build-design.md)"
    )


def resolve_optional_branch_commit(repo_root: Path, branch_name: str) -> str | None:
    try:
        return resolve_branch_commit(repo_root, branch_name)
    except GitOperationError:
        return None


def is_table_separator_line(stripped_line: str) -> bool:
    if "-" not in stripped_line:
        return False
    return TABLE_SEPARATOR_PATTERN.match(stripped_line) is not None


def is_table_header_line(stripped_line: str) -> bool:
    if not stripped_line.startswith("|"):
        return False
    cells = [cell.strip().strip("`*").lower() for cell in stripped_line.strip("|").split("|")]
    non_empty_cells = [cell for cell in cells if cell != ""]
    if len(non_empty_cells) == 0:
        return True
    for cell in non_empty_cells:
        if cell not in TABLE_HEADER_TOKENS:
            return False
    return True


def is_no_delta_line(stripped_line: str) -> bool:
    candidate = stripped_line
    while candidate.startswith(("-", "*", "+", ">")):
        candidate = candidate[1:].strip()

    if "|" in candidate:
        raw_cells = candidate.strip("|").split("|")
        cleaned_cells = [cell.strip().strip("`*") for cell in raw_cells]
        substantive_cells = [
            cell
            for cell in cleaned_cells
            if cell != "" and cell != "-" and NO_DELTA_DECLARATION_PATTERN.match(cell) is None
        ]
        return len(substantive_cells) == 0

    candidate = candidate.strip("`*")
    if candidate == "":
        return True
    return NO_DELTA_DECLARATION_PATTERN.match(candidate) is not None
