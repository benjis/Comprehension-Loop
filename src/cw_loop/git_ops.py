from __future__ import annotations

import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

WORKTREE_ROOT_DIR_NAME = "cw-loop-worktrees"
RUN_BRANCH_PREFIX = "cw-loop/run-"
SLICE_BRANCH_PREFIX = "cw-loop/work-"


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

    verify_artifacts_in_commit_tree(repo_root, slice_head_sha, worktree.slice_id, required_artifact_paths)
    verify_fast_forward_ancestry(repo_root, worktree.base_commit, slice_head_sha, run_branch)
    update_run_branch_atomically(repo_root, run_branch, slice_head_sha, worktree.base_commit)
    return slice_head_sha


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
