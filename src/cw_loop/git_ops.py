from __future__ import annotations

import json
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

WORKTREE_ROOT_DIR_NAME = "cw-loop-worktrees"
RUN_BRANCH_PREFIX = "cw-loop/run-"
SLICE_BRANCH_PREFIX = "cw-loop/work-"
STATE_JSON_RELATIVE_PATH = ".cw/state.json"
CW_SLICES_PREFIX = ".cw/slices/"
CONFLICT_MARKER_START = "<<<<<<<"
CONFLICT_MARKER_MIDDLE = "======="
CONFLICT_MARKER_END = ">>>>>>>"


@dataclass(frozen=True)
class SliceWorktree:
    slice_id: str
    worktree_path: Path
    slice_branch: str
    base_commit: str


@dataclass(frozen=True)
class IncomingSliceContext:
    slice_id: str
    design_markdown: str
    build_design_markdown: str


@dataclass(frozen=True)
class MergeConflictContext:
    slice_id: str
    run_branch: str
    worktree_path: Path
    base_commit: str
    current_run_head: str
    slice_head_sha: str
    conflicted_files: tuple[str, ...]
    incoming_slices: tuple[IncomingSliceContext, ...]


@dataclass(frozen=True)
class MergeOutcome:
    merged_commit: str
    conflict_merged: bool
    conflicted_files: tuple[str, ...] = ()


class GitOperationError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def create_run_branch(repo_root: Path, run_id: str) -> str:
    run_branch = f"{RUN_BRANCH_PREFIX}{run_id}"
    completed = subprocess.run(
        ["git", "-C", str(repo_root), "branch", run_branch, "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        error_text = completed.stderr.strip()
        raise GitOperationError(
            "RUN_BRANCH_CREATE_FAILED",
            f"Failed to create Run Branch '{run_branch}': {error_text}",
        )
    return run_branch


def create_slice_worktree(
    repo_root: Path,
    run_id: str,
    run_branch: str,
    slice_id: str,
) -> SliceWorktree:
    base_commit = resolve_branch_commit(repo_root, run_branch)
    slice_branch = f"{SLICE_BRANCH_PREFIX}{run_id}-{slice_id}"
    # GOTCHA: Keep worktrees under the OS temp dir instead of <repo>/.git/ so agent write guards and search tools work.
    worktree_base_dir = Path(tempfile.gettempdir()) / WORKTREE_ROOT_DIR_NAME / run_id
    worktree_base_dir.mkdir(parents=True, exist_ok=True)
    worktree_path = worktree_base_dir / slice_id

    completed = subprocess.run(
        ["git", "-C", str(repo_root), "worktree", "add", "-b", slice_branch, str(worktree_path), run_branch],
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        error_text = completed.stderr.strip()
        raise GitOperationError(
            "WORKTREE_CREATE_FAILED",
            f"Failed to create worktree for slice '{slice_id}': {error_text}",
        )

    return SliceWorktree(
        slice_id=slice_id,
        worktree_path=worktree_path,
        slice_branch=slice_branch,
        base_commit=base_commit,
    )


def commit_and_merge_slice(
    repo_root: Path,
    run_branch: str,
    worktree: SliceWorktree,
    required_artifact_paths: tuple[str, ...],
    on_conflict_resolve: Callable[[MergeConflictContext], None] | None = None,
    on_conflict_reverify: Callable[[MergeConflictContext, str], None] | None = None,
) -> MergeOutcome:
    stage_and_commit_if_needed(worktree, required_artifact_paths)
    slice_head_sha = resolve_worktree_head_commit(worktree.worktree_path)
    if slice_head_sha == worktree.base_commit:
        raise GitOperationError(
            "EMPTY_SLICE_COMMIT",
            f"Slice '{worktree.slice_id}' produced no commits or file changes relative to '{run_branch}'.",
        )

    current_run_head = resolve_branch_commit(repo_root, run_branch)
    if current_run_head == worktree.base_commit:
        verify_artifacts_in_commit_tree(repo_root, slice_head_sha, worktree.slice_id, required_artifact_paths)
        verify_fast_forward_ancestry(repo_root, worktree.base_commit, slice_head_sha, run_branch)
        update_run_branch_atomically(repo_root, run_branch, slice_head_sha, worktree.base_commit)
        return MergeOutcome(merged_commit=slice_head_sha, conflict_merged=False)

    is_run_branch_forward = check_is_ancestor(repo_root, worktree.base_commit, current_run_head)
    if not is_run_branch_forward:
        raise GitOperationError(
            "MERGE_FAILED",
            f"Run Branch '{run_branch}' diverged or moved backwards from base commit '{worktree.base_commit}'.",
        )

    merge_outcome = merge_advanced_run_branch_into_worktree(
        repo_root=repo_root,
        run_branch=run_branch,
        worktree=worktree,
        current_run_head=current_run_head,
        slice_head_sha=slice_head_sha,
        required_artifact_paths=required_artifact_paths,
        on_conflict_resolve=on_conflict_resolve,
        on_conflict_reverify=on_conflict_reverify,
    )
    if not merge_outcome.conflict_merged:
        verify_artifacts_in_commit_tree(
            repo_root,
            merge_outcome.merged_commit,
            worktree.slice_id,
            required_artifact_paths,
        )
        verify_fast_forward_ancestry(repo_root, current_run_head, merge_outcome.merged_commit, run_branch)
    update_run_branch_atomically(repo_root, run_branch, merge_outcome.merged_commit, current_run_head)
    return merge_outcome


def merge_advanced_run_branch_into_worktree(
    repo_root: Path,
    run_branch: str,
    worktree: SliceWorktree,
    current_run_head: str,
    slice_head_sha: str,
    required_artifact_paths: tuple[str, ...],
    on_conflict_resolve: Callable[[MergeConflictContext], None] | None,
    on_conflict_reverify: Callable[[MergeConflictContext, str], None] | None,
) -> MergeOutcome:
    merge_result = subprocess.run(
        ["git", "-C", str(worktree.worktree_path), "merge", "--no-edit", current_run_head],
        capture_output=True,
        text=True,
        check=False,
    )
    if merge_result.returncode == 0:
        clean_head_sha = resolve_worktree_head_commit(worktree.worktree_path)
        return MergeOutcome(merged_commit=clean_head_sha, conflict_merged=False)

    conflict_files = list_conflicted_files(worktree.worktree_path)
    if len(conflict_files) == 0:
        abort_active_merge(worktree.worktree_path)
        error_text = merge_result.stderr.strip()
        raise GitOperationError(
            "MERGE_FAILED",
            f"Merge conflict while integrating slice '{worktree.slice_id}' into '{run_branch}': {error_text}",
        )

    if conflict_files == [STATE_JSON_RELATIVE_PATH]:
        is_state_merged = premerge_and_stage_state_json(
            repo_root=repo_root,
            worktree=worktree,
            current_run_head=current_run_head,
            slice_head_sha=slice_head_sha,
        )
        if not is_state_merged:
            abort_active_merge(worktree.worktree_path)
            raise GitOperationError(
                "MERGE_FAILED",
                f"Failed to deterministically merge {STATE_JSON_RELATIVE_PATH} for slice '{worktree.slice_id}'.",
            )
        is_committed = commit_merge_no_edit(worktree.worktree_path)
        if not is_committed:
            abort_active_merge(worktree.worktree_path)
            raise GitOperationError(
                "MERGE_FAILED",
                f"Failed to commit deterministic {STATE_JSON_RELATIVE_PATH} merge for slice '{worktree.slice_id}'.",
            )
        state_merged_head = resolve_worktree_head_commit(worktree.worktree_path)
        return MergeOutcome(merged_commit=state_merged_head, conflict_merged=False)

    has_state_json_conflict = STATE_JSON_RELATIVE_PATH in conflict_files
    code_conflict_files = extract_code_conflict_files(conflict_files)
    if on_conflict_resolve is None:
        abort_active_merge(worktree.worktree_path)
        conflict_text = ", ".join(conflict_files)
        raise GitOperationError(
            "MERGE_FAILED",
            f"Merge conflict while integrating slice '{worktree.slice_id}' into '{run_branch}': {conflict_text}",
        )

    if has_state_json_conflict:
        is_state_premerged = premerge_and_stage_state_json(
            repo_root=repo_root,
            worktree=worktree,
            current_run_head=current_run_head,
            slice_head_sha=slice_head_sha,
        )
        if not is_state_premerged:
            abort_active_merge(worktree.worktree_path)
            raise GitOperationError(
                "MERGE_FAILED",
                f"Failed to deterministically pre-merge {STATE_JSON_RELATIVE_PATH} for slice '{worktree.slice_id}'.",
            )

    incoming_slices = collect_incoming_slice_contexts(
        repo_root=repo_root,
        base_commit=worktree.base_commit,
        current_run_head=current_run_head,
        current_slice_id=worktree.slice_id,
        code_conflict_files=code_conflict_files,
    )
    conflict_context = MergeConflictContext(
        slice_id=worktree.slice_id,
        run_branch=run_branch,
        worktree_path=worktree.worktree_path,
        base_commit=worktree.base_commit,
        current_run_head=current_run_head,
        slice_head_sha=slice_head_sha,
        conflicted_files=code_conflict_files,
        incoming_slices=incoming_slices,
    )

    try:
        on_conflict_resolve(conflict_context)
        verify_no_conflict_markers(worktree.worktree_path, code_conflict_files)
        final_head_sha = finalize_resolved_merge_commit(
            worktree=worktree,
            required_artifact_paths=required_artifact_paths,
        )
        verify_dual_merge_ancestry(
            repo_root=repo_root,
            slice_id=worktree.slice_id,
            slice_head_sha=slice_head_sha,
            current_run_head=current_run_head,
            final_head_sha=final_head_sha,
            run_branch=run_branch,
        )
        verify_artifacts_in_commit_tree(
            repo_root=repo_root,
            commit_sha=final_head_sha,
            slice_id=worktree.slice_id,
            required_artifact_paths=required_artifact_paths,
        )
        verify_state_json_preserved(
            repo_root=repo_root,
            current_run_head=current_run_head,
            final_head_sha=final_head_sha,
            slice_id=worktree.slice_id,
        )
        if on_conflict_reverify is not None:
            on_conflict_reverify(conflict_context, final_head_sha)
    except BaseException:
        rollback_failed_merge(worktree.worktree_path, slice_head_sha)
        raise

    return MergeOutcome(
        merged_commit=final_head_sha,
        conflict_merged=True,
        conflicted_files=code_conflict_files,
    )


def verify_no_conflict_markers(worktree_path: Path, conflicted_files: tuple[str, ...]) -> None:
    for relative_path in conflicted_files:
        target_path = worktree_path / relative_path
        if not target_path.is_file():
            continue
        raw_bytes = target_path.read_bytes()
        try:
            decoded_text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError:
            continue
        lines = decoded_text.splitlines()
        for line_number, line_text in enumerate(lines, start=1):
            has_start_marker = line_text.startswith(CONFLICT_MARKER_START)
            has_middle_marker = line_text.strip() == CONFLICT_MARKER_MIDDLE
            has_end_marker = line_text.startswith(CONFLICT_MARKER_END)
            if has_start_marker or has_middle_marker or has_end_marker:
                raise GitOperationError(
                    "MERGE_CONFLICT_UNRESOLVED",
                    f"Unresolved Git conflict marker found in '{relative_path}' at line {line_number}.",
                )


def extract_code_conflict_files(conflict_files: list[str]) -> tuple[str, ...]:
    code_files: list[str] = []
    for relative_path in conflict_files:
        if relative_path != STATE_JSON_RELATIVE_PATH:
            code_files.append(relative_path)
    return tuple(code_files)


def collect_incoming_slice_contexts(
    repo_root: Path,
    base_commit: str,
    current_run_head: str,
    current_slice_id: str,
    code_conflict_files: tuple[str, ...],
) -> tuple[IncomingSliceContext, ...]:
    incoming_slice_ids = collect_incoming_slice_ids(
        repo_root=repo_root,
        base_commit=base_commit,
        current_run_head=current_run_head,
        current_slice_id=current_slice_id,
        code_conflict_files=code_conflict_files,
    )
    contexts: list[IncomingSliceContext] = []
    for incoming_slice_id in incoming_slice_ids:
        design_path = f"{CW_SLICES_PREFIX}{incoming_slice_id}/design.md"
        build_design_path = f"{CW_SLICES_PREFIX}{incoming_slice_id}/build-design.md"
        design_markdown = read_text_file_from_commit(repo_root, current_run_head, design_path)
        build_design_markdown = read_text_file_from_commit(repo_root, current_run_head, build_design_path)
        contexts.append(
            IncomingSliceContext(
                slice_id=incoming_slice_id,
                design_markdown=design_markdown,
                build_design_markdown=build_design_markdown,
            )
        )
    return tuple(contexts)


def collect_incoming_slice_ids(
    repo_root: Path,
    base_commit: str,
    current_run_head: str,
    current_slice_id: str,
    code_conflict_files: tuple[str, ...],
) -> tuple[str, ...]:
    revision_range = f"{base_commit}..{current_run_head}"
    matched_ids = find_slice_ids_in_commit_range(
        repo_root=repo_root,
        revision_range=revision_range,
        current_slice_id=current_slice_id,
        path_filter=code_conflict_files,
    )
    if len(matched_ids) > 0:
        return matched_ids
    fallback_ids = find_slice_ids_in_commit_range(
        repo_root=repo_root,
        revision_range=revision_range,
        current_slice_id=current_slice_id,
        path_filter=(),
    )
    return fallback_ids


def find_slice_ids_in_commit_range(
    repo_root: Path,
    revision_range: str,
    current_slice_id: str,
    path_filter: tuple[str, ...],
) -> tuple[str, ...]:
    log_command = ["git", "-C", str(repo_root), "log", "--first-parent", "--format=%H", revision_range]
    if len(path_filter) > 0:
        log_command.append("--")
        log_command.extend(path_filter)
    log_result = subprocess.run(log_command, capture_output=True, text=True, check=False)
    if log_result.returncode != 0:
        return ()

    found_slice_ids: list[str] = []
    seen_slice_ids: set[str] = set()
    for raw_commit_sha in log_result.stdout.splitlines():
        commit_sha = raw_commit_sha.strip()
        if commit_sha == "":
            continue
        changed_paths = list_commit_changed_paths(repo_root, commit_sha)
        for changed_path in changed_paths:
            candidate_slice_id = extract_slice_id_from_artifact_path(changed_path)
            if candidate_slice_id is None:
                continue
            if candidate_slice_id == current_slice_id:
                continue
            if candidate_slice_id in seen_slice_ids:
                continue
            seen_slice_ids.add(candidate_slice_id)
            found_slice_ids.append(candidate_slice_id)
    return tuple(found_slice_ids)


def list_commit_changed_paths(repo_root: Path, commit_sha: str) -> list[str]:
    diff_result = subprocess.run(
        [
            "git",
            "-C",
            str(repo_root),
            "diff-tree",
            "--no-commit-id",
            "--name-only",
            "-r",
            "-m",
            "--first-parent",
            commit_sha,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if diff_result.returncode != 0:
        return []
    paths: list[str] = []
    for raw_line in diff_result.stdout.splitlines():
        cleaned_line = raw_line.strip()
        if cleaned_line != "":
            paths.append(cleaned_line)
    return paths


def extract_slice_id_from_artifact_path(relative_path: str) -> str | None:
    if not relative_path.startswith(CW_SLICES_PREFIX):
        return None
    remainder = relative_path[len(CW_SLICES_PREFIX) :]
    parts = remainder.split("/", maxsplit=1)
    if len(parts) < 2:
        return None
    candidate_id = parts[0].strip()
    if candidate_id == "":
        return None
    return candidate_id


def read_text_file_from_commit(repo_root: Path, commit_sha: str, relative_path: str) -> str:
    completed = subprocess.run(
        ["git", "-C", str(repo_root), "show", f"{commit_sha}:{relative_path}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        return ""
    return completed.stdout


def finalize_resolved_merge_commit(
    worktree: SliceWorktree,
    required_artifact_paths: tuple[str, ...],
) -> str:
    has_active_merge = check_merge_head_exists(worktree.worktree_path)
    if has_active_merge:
        stage_workspace_changes(worktree, required_artifact_paths)
        remaining_conflicts = list_conflicted_files(worktree.worktree_path)
        if len(remaining_conflicts) > 0:
            conflict_text = ", ".join(remaining_conflicts)
            raise GitOperationError(
                "MERGE_CONFLICT_UNRESOLVED",
                f"Unresolved Git conflict entries remain for slice '{worktree.slice_id}': {conflict_text}",
            )
        is_committed = commit_merge_no_edit(worktree.worktree_path)
        if not is_committed:
            raise GitOperationError(
                "MERGE_FAILED",
                f"Failed to finalize merge commit for slice '{worktree.slice_id}'.",
            )
    else:
        remaining_conflicts = list_conflicted_files(worktree.worktree_path)
        if len(remaining_conflicts) > 0:
            conflict_text = ", ".join(remaining_conflicts)
            raise GitOperationError(
                "MERGE_CONFLICT_UNRESOLVED",
                f"Unresolved Git conflict entries remain for slice '{worktree.slice_id}': {conflict_text}",
            )
        is_clean = check_working_tree_clean(worktree.worktree_path)
        if not is_clean:
            raise GitOperationError(
                "MERGE_CONFLICT_UNRESOLVED",
                f"Slice '{worktree.slice_id}' left uncommitted changes after self-committing the merge.",
            )
    return resolve_worktree_head_commit(worktree.worktree_path)


def verify_dual_merge_ancestry(
    repo_root: Path,
    slice_id: str,
    slice_head_sha: str,
    current_run_head: str,
    final_head_sha: str,
    run_branch: str,
) -> None:
    has_slice_parent = check_is_ancestor(repo_root, slice_head_sha, final_head_sha)
    has_run_parent = check_is_ancestor(repo_root, current_run_head, final_head_sha)
    if not has_slice_parent or not has_run_parent:
        raise GitOperationError(
            "MERGE_CONFLICT_FAILED",
            f"Resolved merge commit for slice '{slice_id}' does not descend from both slice HEAD and '{run_branch}'.",
        )


def verify_state_json_preserved(
    repo_root: Path,
    current_run_head: str,
    final_head_sha: str,
    slice_id: str,
) -> None:
    final_state = read_json_object_from_commit(repo_root, final_head_sha, STATE_JSON_RELATIVE_PATH)
    if final_state is None:
        raise GitOperationError(
            "MERGE_CONFLICT_FAILED",
            f"Merged {STATE_JSON_RELATIVE_PATH} is missing or invalid JSON for slice '{slice_id}'.",
        )
    raw_final_slices = final_state.get("slices")
    if not isinstance(raw_final_slices, dict):
        raise GitOperationError(
            "MERGE_CONFLICT_FAILED",
            f"Merged {STATE_JSON_RELATIVE_PATH} is missing object field 'slices' for slice '{slice_id}'.",
        )
    if slice_id not in raw_final_slices:
        raise GitOperationError(
            "MERGE_CONFLICT_FAILED",
            f"Merged {STATE_JSON_RELATIVE_PATH} lost entry 'slices.{slice_id}'.",
        )
    base_state = read_json_object_from_commit(repo_root, current_run_head, STATE_JSON_RELATIVE_PATH)
    if base_state is None:
        return
    raw_base_slices = base_state.get("slices")
    if not isinstance(raw_base_slices, dict):
        return
    missing_slice_ids: list[str] = []
    for upstream_slice_id in raw_base_slices:
        if upstream_slice_id not in raw_final_slices:
            missing_slice_ids.append(str(upstream_slice_id))
    if len(missing_slice_ids) > 0:
        missing_text = ", ".join(missing_slice_ids)
        raise GitOperationError(
            "MERGE_CONFLICT_FAILED",
            f"Merged {STATE_JSON_RELATIVE_PATH} lost existing Run Branch slice entries: {missing_text}",
        )


def rollback_failed_merge(worktree_path: Path, slice_head_sha: str) -> None:
    has_active_merge = check_merge_head_exists(worktree_path)
    if has_active_merge:
        abort_active_merge(worktree_path)
        return
    current_head = resolve_worktree_head_commit_quietly(worktree_path)
    is_clean = check_working_tree_clean(worktree_path)
    if current_head != slice_head_sha or not is_clean:
        subprocess.run(
            ["git", "-C", str(worktree_path), "reset", "--hard", slice_head_sha],
            capture_output=True,
            text=True,
            check=False,
        )


def check_merge_head_exists(worktree_path: Path) -> bool:
    completed = subprocess.run(
        ["git", "-C", str(worktree_path), "rev-parse", "-q", "--verify", "MERGE_HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    return completed.returncode == 0


def check_working_tree_clean(worktree_path: Path) -> bool:
    completed = subprocess.run(
        ["git", "-C", str(worktree_path), "status", "--porcelain"],
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        return False
    return completed.stdout.strip() == ""


def commit_merge_no_edit(worktree_path: Path) -> bool:
    commit_result = subprocess.run(
        ["git", "-C", str(worktree_path), "commit", "--no-edit"],
        capture_output=True,
        text=True,
        check=False,
    )
    return commit_result.returncode == 0


def resolve_worktree_head_commit_quietly(worktree_path: Path) -> str:
    completed = subprocess.run(
        ["git", "-C", str(worktree_path), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        return ""
    return completed.stdout.strip()


def list_conflicted_files(worktree_path: Path) -> list[str]:
    completed = subprocess.run(
        ["git", "-C", str(worktree_path), "diff", "--name-only", "--diff-filter=U"],
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        return []
    return [line.strip() for line in completed.stdout.splitlines() if line.strip() != ""]


def abort_active_merge(worktree_path: Path) -> None:
    subprocess.run(
        ["git", "-C", str(worktree_path), "merge", "--abort"],
        capture_output=True,
        text=True,
        check=False,
    )


def premerge_and_stage_state_json(
    repo_root: Path,
    worktree: SliceWorktree,
    current_run_head: str,
    slice_head_sha: str,
) -> bool:
    base_state = read_json_object_from_commit(repo_root, current_run_head, STATE_JSON_RELATIVE_PATH)
    slice_state = read_json_object_from_commit(repo_root, slice_head_sha, STATE_JSON_RELATIVE_PATH)
    if base_state is None or slice_state is None:
        return False

    raw_base_slices = base_state.get("slices")
    if raw_base_slices is None:
        merged_slices: dict[str, object] = {}
    elif isinstance(raw_base_slices, dict):
        merged_slices = dict(raw_base_slices)
    else:
        return False

    raw_slice_entries = slice_state.get("slices")
    if not isinstance(raw_slice_entries, dict):
        return False
    if worktree.slice_id not in raw_slice_entries:
        return False

    merged_state = dict(base_state)
    merged_slices[worktree.slice_id] = raw_slice_entries[worktree.slice_id]
    merged_state["slices"] = merged_slices

    state_file_path = worktree.worktree_path / STATE_JSON_RELATIVE_PATH
    state_file_path.parent.mkdir(parents=True, exist_ok=True)
    state_file_path.write_text(json.dumps(merged_state, indent=2) + "\n", encoding="utf-8")

    stage_result = subprocess.run(
        ["git", "-C", str(worktree.worktree_path), "add", "-f", STATE_JSON_RELATIVE_PATH],
        capture_output=True,
        text=True,
        check=False,
    )
    return stage_result.returncode == 0


def read_json_object_from_commit(
    repo_root: Path,
    commit_sha: str,
    relative_path: str,
) -> dict[str, object] | None:
    completed = subprocess.run(
        ["git", "-C", str(repo_root), "show", f"{commit_sha}:{relative_path}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        return None
    try:
        parsed = json.loads(completed.stdout)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict):
        return None
    return parsed


def check_is_ancestor(repo_root: Path, ancestor_sha: str, descendant_sha: str) -> bool:
    ancestry_check = subprocess.run(
        ["git", "-C", str(repo_root), "merge-base", "--is-ancestor", ancestor_sha, descendant_sha],
        capture_output=True,
        text=True,
        check=False,
    )
    return ancestry_check.returncode == 0


def cleanup_slice_worktree(repo_root: Path, worktree: SliceWorktree) -> None:
    subprocess.run(
        ["git", "-C", str(repo_root), "worktree", "remove", "--force", str(worktree.worktree_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    subprocess.run(
        ["git", "-C", str(repo_root), "branch", "-D", worktree.slice_branch],
        capture_output=True,
        text=True,
        check=False,
    )
    remove_directory_if_empty(worktree.worktree_path.parent)


def prune_stale_worktree_state(
    repo_root: Path,
    worktree_path: Path | None,
    slice_branch: str | None,
) -> None:
    if worktree_path is not None and worktree_path.exists():
        subprocess.run(
            ["git", "-C", str(repo_root), "worktree", "remove", "--force", str(worktree_path)],
            capture_output=True,
            text=True,
            check=False,
        )
    subprocess.run(
        ["git", "-C", str(repo_root), "worktree", "prune"],
        capture_output=True,
        text=True,
        check=False,
    )
    if slice_branch is not None and slice_branch != "":
        subprocess.run(
            ["git", "-C", str(repo_root), "branch", "-D", slice_branch],
            capture_output=True,
            text=True,
            check=False,
        )
    if worktree_path is not None:
        remove_directory_if_empty(worktree_path.parent)


def resolve_git_common_dir(repo_root: Path) -> Path:
    completed = subprocess.run(
        ["git", "-C", str(repo_root), "rev-parse", "--git-common-dir"],
        capture_output=True,
        text=True,
        check=False,
    )
    raw_dir = completed.stdout.strip()
    if completed.returncode != 0 or raw_dir == "":
        error_text = completed.stderr.strip()
        raise GitOperationError(
            "GIT_COMMON_DIR_FAILED",
            f"Failed to resolve Git common directory for '{repo_root}': {error_text}",
        )
    candidate_path = Path(raw_dir)
    if candidate_path.is_absolute():
        return candidate_path.resolve()
    return (repo_root / candidate_path).resolve()


def stage_workspace_changes(
    worktree: SliceWorktree,
    required_artifact_paths: tuple[str, ...],
) -> None:
    add_all_result = subprocess.run(
        ["git", "-C", str(worktree.worktree_path), "add", "-A"],
        capture_output=True,
        text=True,
        check=False,
    )
    if add_all_result.returncode != 0:
        error_text = add_all_result.stderr.strip()
        raise GitOperationError(
            "COMMIT_FAILED",
            f"Failed to stage changes for slice '{worktree.slice_id}': {error_text}",
        )

    existing_artifacts: list[str] = []
    for relative_path in required_artifact_paths:
        artifact_path = worktree.worktree_path / relative_path
        if artifact_path.exists():
            existing_artifacts.append(relative_path)

    if len(existing_artifacts) > 0:
        force_add_command = ["git", "-C", str(worktree.worktree_path), "add", "-f", *existing_artifacts]
        force_add_result = subprocess.run(
            force_add_command,
            capture_output=True,
            text=True,
            check=False,
        )
        if force_add_result.returncode != 0:
            error_text = force_add_result.stderr.strip()
            raise GitOperationError(
                "COMMIT_FAILED",
                f"Failed to force-stage CW artifacts for slice '{worktree.slice_id}': {error_text}",
            )


def stage_and_commit_if_needed(
    worktree: SliceWorktree,
    required_artifact_paths: tuple[str, ...],
) -> None:
    stage_workspace_changes(worktree, required_artifact_paths)

    diff_check = subprocess.run(
        ["git", "-C", str(worktree.worktree_path), "diff", "--cached", "--quiet"],
        capture_output=True,
        text=True,
        check=False,
    )
    has_staged_changes = diff_check.returncode == 1
    if diff_check.returncode not in (0, 1):
        error_text = diff_check.stderr.strip()
        raise GitOperationError(
            "COMMIT_FAILED",
            f"Failed to inspect staged changes for slice '{worktree.slice_id}': {error_text}",
        )

    if has_staged_changes:
        commit_message = f"cw-loop: complete {worktree.slice_id}"
        commit_result = subprocess.run(
            ["git", "-C", str(worktree.worktree_path), "commit", "-m", commit_message],
            capture_output=True,
            text=True,
            check=False,
        )
        if commit_result.returncode != 0:
            error_text = commit_result.stderr.strip()
            raise GitOperationError(
                "COMMIT_FAILED",
                f"Failed to commit slice '{worktree.slice_id}': {error_text}",
            )


def verify_artifacts_in_commit_tree(
    repo_root: Path,
    commit_sha: str,
    slice_id: str,
    required_artifact_paths: tuple[str, ...],
) -> None:
    missing_paths: list[str] = []
    for relative_path in required_artifact_paths:
        object_spec = f"{commit_sha}:{relative_path}"
        check_result = subprocess.run(
            ["git", "-C", str(repo_root), "cat-file", "-e", object_spec],
            capture_output=True,
            text=True,
            check=False,
        )
        if check_result.returncode != 0:
            missing_paths.append(relative_path)

    if len(missing_paths) > 0:
        formatted_paths = ", ".join(missing_paths)
        raise GitOperationError(
            "MISSING_COMMITTED_ARTIFACTS",
            f"Slice '{slice_id}' commit is missing required CW artifact(s): {formatted_paths}",
        )


def verify_fast_forward_ancestry(
    repo_root: Path,
    base_commit: str,
    slice_head_sha: str,
    run_branch: str,
) -> None:
    ancestry_check = subprocess.run(
        ["git", "-C", str(repo_root), "merge-base", "--is-ancestor", base_commit, slice_head_sha],
        capture_output=True,
        text=True,
        check=False,
    )
    if ancestry_check.returncode != 0:
        raise GitOperationError(
            "MERGE_FAILED",
            f"Slice commit '{slice_head_sha}' cannot fast-forward '{run_branch}'.",
        )


def update_run_branch_atomically(
    repo_root: Path,
    run_branch: str,
    new_commit_sha: str,
    expected_old_commit_sha: str,
) -> None:
    ref_name = f"refs/heads/{run_branch}"
    update_result = subprocess.run(
        ["git", "-C", str(repo_root), "update-ref", ref_name, new_commit_sha, expected_old_commit_sha],
        capture_output=True,
        text=True,
        check=False,
    )
    if update_result.returncode != 0:
        error_text = update_result.stderr.strip()
        raise GitOperationError(
            "MERGE_FAILED",
            f"Failed to fast-forward Run Branch '{run_branch}': {error_text}",
        )


def resolve_branch_commit(repo_root: Path, branch_name: str) -> str:
    ref_name = f"refs/heads/{branch_name}"
    completed = subprocess.run(
        ["git", "-C", str(repo_root), "rev-parse", ref_name],
        capture_output=True,
        text=True,
        check=False,
    )
    commit_sha = completed.stdout.strip()
    if completed.returncode != 0 or commit_sha == "":
        error_text = completed.stderr.strip()
        raise GitOperationError(
            "RUN_BRANCH_RESOLVE_FAILED",
            f"Failed to resolve commit for branch '{branch_name}': {error_text}",
        )
    return commit_sha


def resolve_worktree_head_commit(worktree_path: Path) -> str:
    completed = subprocess.run(
        ["git", "-C", str(worktree_path), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    commit_sha = completed.stdout.strip()
    if completed.returncode != 0 or commit_sha == "":
        error_text = completed.stderr.strip()
        raise GitOperationError(
            "COMMIT_FAILED",
            f"Failed to resolve HEAD commit in worktree '{worktree_path}': {error_text}",
        )
    return commit_sha


def remove_directory_if_empty(directory_path: Path) -> None:
    if not directory_path.exists():
        return
    try:
        remaining_entries = list(directory_path.iterdir())
    except OSError:
        return
    if len(remaining_entries) == 0:
        try:
            directory_path.rmdir()
        except OSError:
            return
