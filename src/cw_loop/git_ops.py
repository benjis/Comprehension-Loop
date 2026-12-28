from __future__ import annotations

import json
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

WORKTREE_ROOT_DIR_NAME = "cw-loop-worktrees"
RUN_BRANCH_PREFIX = "cw-loop/run-"
SLICE_BRANCH_PREFIX = "cw-loop/work-"
STATE_JSON_RELATIVE_PATH = ".cw/state.json"


@dataclass(frozen=True)
class SliceWorktree:
    slice_id: str
    worktree_path: Path
    slice_branch: str
    base_commit: str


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
) -> str:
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
        return slice_head_sha

    is_run_branch_forward = check_is_ancestor(repo_root, worktree.base_commit, current_run_head)
    if not is_run_branch_forward:
        raise GitOperationError(
            "MERGE_FAILED",
            f"Run Branch '{run_branch}' diverged or moved backwards from base commit '{worktree.base_commit}'.",
        )

    final_head_sha = merge_advanced_run_branch_into_worktree(
        repo_root=repo_root,
        run_branch=run_branch,
        worktree=worktree,
        current_run_head=current_run_head,
        slice_head_sha=slice_head_sha,
    )
    verify_artifacts_in_commit_tree(repo_root, final_head_sha, worktree.slice_id, required_artifact_paths)
    verify_fast_forward_ancestry(repo_root, current_run_head, final_head_sha, run_branch)
    update_run_branch_atomically(repo_root, run_branch, final_head_sha, current_run_head)
    return final_head_sha


def merge_advanced_run_branch_into_worktree(
    repo_root: Path,
    run_branch: str,
    worktree: SliceWorktree,
    current_run_head: str,
    slice_head_sha: str,
) -> str:
    merge_result = subprocess.run(
        ["git", "-C", str(worktree.worktree_path), "merge", "--no-edit", current_run_head],
        capture_output=True,
        text=True,
        check=False,
    )
    if merge_result.returncode != 0:
        conflict_files = list_conflicted_files(worktree.worktree_path)
        if conflict_files != [STATE_JSON_RELATIVE_PATH]:
            abort_active_merge(worktree.worktree_path)
            if len(conflict_files) > 0:
                conflict_text = ", ".join(conflict_files)
            else:
                conflict_text = merge_result.stderr.strip()
            raise GitOperationError(
                "MERGE_FAILED",
                f"Merge conflict while integrating slice '{worktree.slice_id}' into '{run_branch}': {conflict_text}",
            )

        is_state_merged = resolve_state_json_conflict(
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

    return resolve_worktree_head_commit(worktree.worktree_path)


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


def resolve_state_json_conflict(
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
    if stage_result.returncode != 0:
        return False

    commit_result = subprocess.run(
        ["git", "-C", str(worktree.worktree_path), "commit", "--no-edit"],
        capture_output=True,
        text=True,
        check=False,
    )
    return commit_result.returncode == 0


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


def stage_and_commit_if_needed(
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
