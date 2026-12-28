from __future__ import annotations

import heapq
import json
import re
import subprocess
from collections.abc import Iterable
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

COMPLETED_STATUSES = frozenset({"completed", "done"})
DEFAULT_SLICE_STATUS = "ready-for-design"
MAX_REPORTED_DIRTY_PATHS = 5
SLICE_FILE_NAME = "slice.md"
BUILD_DESIGN_FILE_NAME = "build-design.md"
BLOCKED_BY_PATTERN = re.compile(r"^\*\*blocked\s+by:\*\*\s*(.*)$", re.IGNORECASE)
STATUS_PATTERN = re.compile(r"^\*\*status:\*\*\s*(.*)$", re.IGNORECASE)


class SliceClassification(str, Enum):
    PENDING = "pending"
    COMPLETED_SKIP = "completed_skip"
    USER_SKIP = "user_skip"
    SUSPECTED_COMPLETED = "suspected_completed"


@dataclass(frozen=True)
class SliceNode:
    slice_id: str
    blocked_by: tuple[str, ...]
    declared_status: str
    state_status: str | None
    has_build_design: bool


@dataclass(frozen=True)
class PlannedSlice:
    slice_id: str
    blocked_by: tuple[str, ...]
    classification: SliceClassification


@dataclass(frozen=True)
class RunScope:
    repo_root: Path
    ordered_slices: tuple[PlannedSlice, ...]
    warnings: tuple[str, ...]

    def queued_ids(self) -> tuple[str, ...]:
        queued: list[str] = []
        for planned_slice in self.ordered_slices:
            is_queued = (
                planned_slice.classification == SliceClassification.PENDING
                or planned_slice.classification == SliceClassification.SUSPECTED_COMPLETED
            )
            if is_queued:
                queued.append(planned_slice.slice_id)
        return tuple(queued)


class ScopeValidationError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def build_run_scope(repo_root: Path, skip_ids: Iterable[str] = ()) -> RunScope:
    resolved_root = resolve_git_repository_root(repo_root)
    ensure_clean_worktree(resolved_root)
    state_statuses = load_state_statuses(resolved_root)
    slice_nodes = load_slice_nodes(resolved_root, state_statuses)
    nodes_by_id = index_slice_nodes(slice_nodes)
    validate_dependencies_exist(slice_nodes, nodes_by_id)
    ordered_ids = sort_slices_topologically(slice_nodes)
    requested_skip_ids = validate_skip_ids(skip_ids, nodes_by_id)

    planned_slices: list[PlannedSlice] = []
    for slice_id in ordered_ids:
        slice_node = nodes_by_id[slice_id]
        classification = classify_slice(slice_node, requested_skip_ids)
        planned_slice = PlannedSlice(
            slice_id=slice_node.slice_id,
            blocked_by=slice_node.blocked_by,
            classification=classification,
        )
        planned_slices.append(planned_slice)

    planned_tuple = tuple(planned_slices)
    warnings = compute_skip_warnings(planned_tuple)
    return RunScope(
        repo_root=resolved_root,
        ordered_slices=planned_tuple,
        warnings=warnings,
    )


def apply_user_skips(scope: RunScope, extra_skip_ids: Iterable[str]) -> RunScope:
    known_ids = {planned_slice.slice_id for planned_slice in scope.ordered_slices}
    validated_extra_skips = validate_skip_ids(extra_skip_ids, known_ids)

    updated_slices: list[PlannedSlice] = []
    for planned_slice in scope.ordered_slices:
        is_newly_skipped = (
            planned_slice.slice_id in validated_extra_skips
            and planned_slice.classification != SliceClassification.COMPLETED_SKIP
        )
        if is_newly_skipped:
            updated_slice = PlannedSlice(
                slice_id=planned_slice.slice_id,
                blocked_by=planned_slice.blocked_by,
                classification=SliceClassification.USER_SKIP,
            )
            updated_slices.append(updated_slice)
        else:
            updated_slices.append(planned_slice)

    updated_tuple = tuple(updated_slices)
    warnings = compute_skip_warnings(updated_tuple)
    return RunScope(
        repo_root=scope.repo_root,
        ordered_slices=updated_tuple,
        warnings=warnings,
    )


def resolve_git_repository_root(target_path: Path) -> Path:
    if not target_path.exists() or not target_path.is_dir():
        raise ScopeValidationError(
            "NOT_A_GIT_REPO",
            f"Target path is not a valid directory: {target_path}",
        )

    completed = subprocess.run(
        ["git", "-C", str(target_path), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        check=False,
    )
    output_text = completed.stdout.strip()
    if completed.returncode != 0 or output_text == "":
        raise ScopeValidationError(
            "NOT_A_GIT_REPO",
            f"Target path is not inside a Git repository: {target_path}",
        )
    return Path(output_text).resolve()


def ensure_clean_worktree(repo_root: Path) -> None:
    completed = subprocess.run(
        ["git", "-C", str(repo_root), "status", "--porcelain=v1", "-z", "--untracked-files=all"],
        capture_output=True,
        text=False,
        check=False,
    )
    if completed.returncode != 0:
        raise ScopeValidationError(
            "NOT_A_GIT_REPO",
            f"Failed to inspect Git worktree status: {repo_root}",
        )

    dirty_paths = parse_porcelain_z_paths(completed.stdout)
    if len(dirty_paths) > 0:
        preview_paths = dirty_paths[:MAX_REPORTED_DIRTY_PATHS]
        formatted_paths = ", ".join(preview_paths)
        raise ScopeValidationError(
            "DIRTY_WORKTREE",
            f"Uncommitted changes found ({formatted_paths}). Commit or stash all changes before running cw-loop.",
        )


def parse_porcelain_z_paths(raw_output: bytes) -> list[str]:
    if len(raw_output) == 0:
        return []

    records = raw_output.split(b"\0")
    paths: list[str] = []
    index = 0
    while index < len(records):
        entry = records[index]
        if len(entry) >= 4:
            status_bytes = entry[:2]
            path_text = entry[3:].decode("utf-8", errors="replace")
            paths.append(path_text)
            is_rename_or_copy = b"R" in status_bytes or b"C" in status_bytes
            if is_rename_or_copy:
                # GOTCHA: porcelain -z emits the original path as the next NUL-delimited field for renames/copies.
                index += 1
        index += 1
    return paths


def load_state_statuses(repo_root: Path) -> dict[str, str | None]:
    state_path = repo_root / ".cw" / "state.json"
    if not state_path.exists():
        return {}

    try:
        raw_text = state_path.read_text(encoding="utf-8")
        parsed_data = json.loads(raw_text)
    except (OSError, json.JSONDecodeError) as error:
        raise ScopeValidationError(
            "INVALID_STATE_FILE",
            f"Failed to read or parse .cw/state.json: {error}",
        ) from error

    if not isinstance(parsed_data, dict):
        raise ScopeValidationError(
            "INVALID_STATE_FILE",
            ".cw/state.json root must be a JSON object.",
        )

    if "slices" not in parsed_data:
        return {}

    raw_slices = parsed_data["slices"]
    if not isinstance(raw_slices, dict):
        raise ScopeValidationError(
            "INVALID_STATE_FILE",
            ".cw/state.json field 'slices' must be a JSON object.",
        )

    statuses: dict[str, str | None] = {}
    for slice_id, raw_entry in raw_slices.items():
        if not isinstance(slice_id, str) or not isinstance(raw_entry, dict):
            raise ScopeValidationError(
                "INVALID_STATE_FILE",
                f".cw/state.json entry for slice '{slice_id}' must be a JSON object.",
            )
        if "status" not in raw_entry or raw_entry["status"] is None:
            statuses[slice_id] = None
        else:
            raw_status = raw_entry["status"]
            if not isinstance(raw_status, str):
                raise ScopeValidationError(
                    "INVALID_STATE_FILE",
                    f".cw/state.json status for slice '{slice_id}' must be a string or null.",
                )
            statuses[slice_id] = raw_status.strip().lower()
    return statuses


def load_slice_nodes(repo_root: Path, state_statuses: dict[str, str | None]) -> list[SliceNode]:
    slices_directory = repo_root / ".cw" / "slices"
    if not slices_directory.exists() or not slices_directory.is_dir():
        raise ScopeValidationError(
            "EMPTY_SLICES",
            "No slices found: .cw/slices/ directory does not exist.",
        )

    nodes: list[SliceNode] = []
    entries = sorted(slices_directory.iterdir(), key=lambda path: path.name)
    for entry in entries:
        if not entry.is_dir():
            continue
        slice_file_path = entry / SLICE_FILE_NAME
        if not slice_file_path.is_file():
            continue
        slice_id = entry.name
        blocked_by, declared_status = parse_slice_metadata(slice_id, slice_file_path)
        state_status = state_statuses.get(slice_id, None)
        has_build_design = (entry / BUILD_DESIGN_FILE_NAME).is_file()
        node = SliceNode(
            slice_id=slice_id,
            blocked_by=blocked_by,
            declared_status=declared_status,
            state_status=state_status,
            has_build_design=has_build_design,
        )
        nodes.append(node)

    if len(nodes) == 0:
        raise ScopeValidationError(
            "EMPTY_SLICES",
            "No slices found under .cw/slices/*/slice.md.",
        )
    return nodes


def parse_slice_metadata(slice_id: str, slice_file_path: Path) -> tuple[tuple[str, ...], str]:
    try:
        content = slice_file_path.read_text(encoding="utf-8")
    except OSError as error:
        raise ScopeValidationError(
            "INVALID_SLICE_FORMAT",
            f"Unable to read {slice_id}/{SLICE_FILE_NAME}: {error}",
        ) from error

    blocked_by_raw: str | None = None
    declared_status = DEFAULT_SLICE_STATUS

    for line in content.splitlines():
        stripped_line = line.strip()
        if blocked_by_raw is None:
            blocked_match = BLOCKED_BY_PATTERN.match(stripped_line)
            if blocked_match is not None:
                blocked_by_raw = blocked_match.group(1).strip()
        status_match = STATUS_PATTERN.match(stripped_line)
        if status_match is not None:
            status_candidate = status_match.group(1).strip().lower()
            if status_candidate != "":
                declared_status = status_candidate

    if blocked_by_raw is None:
        raise ScopeValidationError(
            "INVALID_SLICE_FORMAT",
            f"Slice '{slice_id}' is missing required '**Blocked by:**' field.",
        )

    blocked_by = parse_blocked_by_value(blocked_by_raw)
    return blocked_by, declared_status


def parse_blocked_by_value(raw_value: str) -> tuple[str, ...]:
    normalized = raw_value.strip()
    lowered = normalized.lower()
    is_empty_marker = (
        lowered == ""
        or lowered == "none"
        or lowered.startswith("none (")
        or lowered.startswith("none（")
        or lowered.startswith("none(")
    )
    if is_empty_marker:
        return ()

    unified_commas = normalized.replace("，", ",")
    parts = unified_commas.split(",")
    dependencies: list[str] = []
    for part in parts:
        cleaned = part.strip()
        if cleaned != "":
            dependencies.append(cleaned)
    return tuple(dependencies)


def index_slice_nodes(slice_nodes: list[SliceNode]) -> dict[str, SliceNode]:
    nodes_by_id: dict[str, SliceNode] = {}
    for node in slice_nodes:
        nodes_by_id[node.slice_id] = node
    return nodes_by_id


def validate_dependencies_exist(
    slice_nodes: list[SliceNode],
    nodes_by_id: dict[str, SliceNode],
) -> None:
    missing_edges: list[str] = []
    for node in slice_nodes:
        for dependency_id in node.blocked_by:
            if dependency_id not in nodes_by_id:
                missing_edges.append(f"{node.slice_id} -> {dependency_id}")

    if len(missing_edges) > 0:
        formatted_edges = ", ".join(missing_edges)
        raise ScopeValidationError(
            "MISSING_DEPENDENCY",
            f"Missing dependency reference(s): {formatted_edges}",
        )


def sort_slices_topologically(slice_nodes: list[SliceNode]) -> list[str]:
    in_degree: dict[str, int] = {}
    dependents: dict[str, list[str]] = {}
    for node in slice_nodes:
        in_degree[node.slice_id] = 0
        dependents[node.slice_id] = []

    for node in slice_nodes:
        unique_dependencies = list(dict.fromkeys(node.blocked_by))
        in_degree[node.slice_id] = len(unique_dependencies)
        for dependency_id in unique_dependencies:
            dependents[dependency_id].append(node.slice_id)

    ready_heap: list[str] = []
    for slice_id, degree in in_degree.items():
        if degree == 0:
            heapq.heappush(ready_heap, slice_id)

    ordered_ids: list[str] = []
    while len(ready_heap) > 0:
        current_id = heapq.heappop(ready_heap)
        ordered_ids.append(current_id)
        for next_id in dependents[current_id]:
            in_degree[next_id] -= 1
            if in_degree[next_id] == 0:
                heapq.heappush(ready_heap, next_id)

    if len(ordered_ids) < len(slice_nodes):
        cycle_path = find_dependency_cycle(slice_nodes)
        formatted_cycle = " -> ".join(cycle_path)
        raise ScopeValidationError(
            "DEPENDENCY_CYCLE",
            f"Circular dependency detected: {formatted_cycle}",
        )

    return ordered_ids


def find_dependency_cycle(slice_nodes: list[SliceNode]) -> list[str]:
    dependencies_by_id: dict[str, tuple[str, ...]] = {}
    for node in slice_nodes:
        dependencies_by_id[node.slice_id] = node.blocked_by

    sorted_ids = sorted(dependencies_by_id.keys())
    visiting: list[str] = []
    visiting_set: set[str] = set()
    visited_set: set[str] = set()

    def search_from(current_id: str) -> list[str] | None:
        visiting.append(current_id)
        visiting_set.add(current_id)
        for dependency_id in dependencies_by_id[current_id]:
            if dependency_id in visiting_set:
                cycle_start = visiting.index(dependency_id)
                return visiting[cycle_start:] + [dependency_id]
            if dependency_id not in visited_set:
                found_cycle = search_from(dependency_id)
                if found_cycle is not None:
                    return found_cycle
        visiting.pop()
        visiting_set.remove(current_id)
        visited_set.add(current_id)
        return None

    for slice_id in sorted_ids:
        if slice_id not in visited_set:
            found_cycle = search_from(slice_id)
            if found_cycle is not None:
                return found_cycle
    return []


def validate_skip_ids(skip_ids: Iterable[str], known_ids: Iterable[str]) -> set[str]:
    known_id_set = set(known_ids)
    validated: set[str] = set()
    unknown_ids: list[str] = []
    for raw_id in skip_ids:
        cleaned = raw_id.strip()
        if cleaned == "":
            continue
        if cleaned not in known_id_set:
            unknown_ids.append(cleaned)
        else:
            validated.add(cleaned)

    if len(unknown_ids) > 0:
        formatted_ids = ", ".join(unknown_ids)
        raise ScopeValidationError(
            "UNKNOWN_SKIP_ID",
            f"Unknown slice ID(s) in skip list: {formatted_ids}",
        )
    return validated


def classify_slice(slice_node: SliceNode, skip_ids: set[str]) -> SliceClassification:
    is_declared_completed = slice_node.declared_status in COMPLETED_STATUSES
    is_state_completed = (
        slice_node.state_status is not None and slice_node.state_status in COMPLETED_STATUSES
    )
    if is_declared_completed or is_state_completed:
        return SliceClassification.COMPLETED_SKIP
    if slice_node.slice_id in skip_ids:
        return SliceClassification.USER_SKIP
    if slice_node.has_build_design:
        return SliceClassification.SUSPECTED_COMPLETED
    return SliceClassification.PENDING


def compute_skip_warnings(planned_slices: tuple[PlannedSlice, ...]) -> tuple[str, ...]:
    manually_skipped_ids: set[str] = set()
    for planned_slice in planned_slices:
        if planned_slice.classification == SliceClassification.USER_SKIP:
            manually_skipped_ids.add(planned_slice.slice_id)

    warnings: list[str] = []
    for planned_slice in planned_slices:
        is_queued = (
            planned_slice.classification == SliceClassification.PENDING
            or planned_slice.classification == SliceClassification.SUSPECTED_COMPLETED
        )
        if not is_queued:
            continue
        for dependency_id in planned_slice.blocked_by:
            if dependency_id in manually_skipped_ids:
                warnings.append(
                    f"{planned_slice.slice_id} depends on manually skipped {dependency_id}; "
                    "ensure upstream code is already in place."
                )
    return tuple(warnings)
