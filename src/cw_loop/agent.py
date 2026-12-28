from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path

from cw_loop.git_ops import (
    STATE_JSON_RELATIVE_PATH,
    IncomingSliceContext,
    read_json_object_from_commit,
)
from cw_loop.scope import COMPLETED_STATUSES

AGENT_CMD_ENV_VAR = "CW_LOOP_AGENT_CMD"
FEEDBACK_ENV_VAR = "CW_LOOP_FEEDBACK"
FAILURE_SUMMARY_ENV_VAR = "CW_LOOP_FAILURE_SUMMARY"
CONFLICT_FILES_ENV_VAR = "CW_LOOP_CONFLICT_FILES"
INCOMING_SLICES_ENV_VAR = "CW_LOOP_INCOMING_SLICES"
ALLOWED_PLACEHOLDERS = frozenset({"phase", "slice_id", "worktree"})
PLACEHOLDER_PATTERN = re.compile(r"\{([^{}]+)\}")
DETAILS_BLOCK_PATTERN = re.compile(r"<details\b[^>]*>.*?</details>", re.IGNORECASE | re.DOTALL)
DEFAULT_DESIGN_SUMMARY_MAX_LINES = 20
MAX_FAILURE_SUMMARY_LINES = 20
MAX_FAILURE_SUMMARY_CHARS = 2000
MAX_CONFLICT_CONTEXT_CHARS = 4000


class AgentPhase(str, Enum):
    DESIGN = "design"
    BUILD = "build"
    MERGE_CONFLICT = "merge_conflict"


@dataclass(frozen=True)
class AgentInvocation:
    phase: AgentPhase
    slice_id: str
    worktree_path: Path
    run_branch: str
    repo_root: Path
    feedback: str | None = None
    failure_summary: str | None = None
    log_path: Path | None = None
    conflict_files: tuple[str, ...] = ()
    incoming_contexts: tuple[IncomingSliceContext, ...] = ()


class AgentContractError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def resolve_agent_command(cli_agent_cmd: str | None) -> str:
    if cli_agent_cmd is not None:
        raw_command = cli_agent_cmd
    else:
        raw_command = os.environ.get(AGENT_CMD_ENV_VAR)

    if raw_command is None:
        raise AgentContractError(
            "MISSING_AGENT_CMD",
            f"No headless agent command configured. Pass --agent-cmd or set {AGENT_CMD_ENV_VAR}.",
        )

    cleaned_command = raw_command.strip()
    if cleaned_command == "":
        raise AgentContractError(
            "INVALID_AGENT_CMD",
            "Headless agent command cannot be empty or whitespace.",
        )

    tokens = tokenize_agent_command(cleaned_command)
    if len(tokens) == 0:
        raise AgentContractError(
            "INVALID_AGENT_CMD",
            "Headless agent command produced no executable tokens.",
        )

    validate_command_placeholders(tokens)
    return cleaned_command


def run_headless_agent(command_template: str, invocation: AgentInvocation) -> None:
    raw_tokens = tokenize_agent_command(command_template)
    validate_command_placeholders(raw_tokens)
    resolved_tokens = render_command_tokens(raw_tokens, invocation)
    prompt_text = build_stdin_prompt(invocation)
    subprocess_env = build_subprocess_environment(invocation)

    try:
        completed = subprocess.run(
            resolved_tokens,
            cwd=str(invocation.worktree_path),
            input=prompt_text,
            env=subprocess_env,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as error:
        append_agent_log_entry(
            invocation=invocation,
            stdout_text="",
            stderr_text=str(error),
            exit_status="OSError",
        )
        raise AgentContractError(
            "AGENT_EXECUTION_FAILED",
            f"Failed to start headless agent for slice '{invocation.slice_id}' ({invocation.phase.value}): {error}",
        ) from error

    append_agent_log_entry(
        invocation=invocation,
        stdout_text=completed.stdout,
        stderr_text=completed.stderr,
        exit_status=str(completed.returncode),
    )

    if completed.returncode != 0:
        failure_detail = format_agent_failure_detail(completed.stderr, completed.stdout)
        if failure_detail != "":
            detail_text = f" ({failure_detail})"
        else:
            detail_text = ""
        raise AgentContractError(
            "AGENT_EXECUTION_FAILED",
            (
                f"Headless agent failed for slice '{invocation.slice_id}' "
                f"during {invocation.phase.value} with exit code {completed.returncode}{detail_text}."
            ),
        )


def append_agent_log_entry(
    invocation: AgentInvocation,
    stdout_text: str,
    stderr_text: str,
    exit_status: str,
) -> None:
    if invocation.log_path is None:
        return
    invocation.log_path.parent.mkdir(parents=True, exist_ok=True)
    timestamp_iso = datetime.now(timezone.utc).isoformat()
    log_block = (
        f"=== [{timestamp_iso}] phase={invocation.phase.value} slice={invocation.slice_id} ===\n"
        f"--- stdout ---\n"
        f"{stdout_text}\n"
        f"--- stderr ---\n"
        f"{stderr_text}\n"
        f"--- exit_code={exit_status} ---\n"
    )
    with invocation.log_path.open("a", encoding="utf-8") as log_handle:
        log_handle.write(log_block)


def format_agent_failure_detail(stderr_text: str, stdout_text: str) -> str:
    cleaned_stderr = stderr_text.strip()
    cleaned_stdout = stdout_text.strip()

    if cleaned_stderr == "" and cleaned_stdout == "":
        return ""
    if cleaned_stderr != "" and cleaned_stdout == "":
        return truncate_tail_text(cleaned_stderr, MAX_FAILURE_SUMMARY_LINES, MAX_FAILURE_SUMMARY_CHARS)
    if cleaned_stderr == "" and cleaned_stdout != "":
        return truncate_tail_text(cleaned_stdout, MAX_FAILURE_SUMMARY_LINES, MAX_FAILURE_SUMMARY_CHARS)

    stderr_header = "stderr:\n"
    stdout_header = "\nstdout:\n"
    header_chars = len(stderr_header) + len(stdout_header)
    available_lines = max(2, MAX_FAILURE_SUMMARY_LINES - 2)
    available_chars = max(2, MAX_FAILURE_SUMMARY_CHARS - header_chars)

    stderr_line_count = len(cleaned_stderr.splitlines())
    stdout_line_count = len(cleaned_stdout.splitlines())
    stderr_line_budget, stdout_line_budget = split_tail_budget(
        stderr_line_count,
        stdout_line_count,
        available_lines,
    )
    stderr_char_budget, stdout_char_budget = split_tail_budget(
        len(cleaned_stderr),
        len(cleaned_stdout),
        available_chars,
    )

    stderr_tail = truncate_tail_text(cleaned_stderr, stderr_line_budget, stderr_char_budget)
    stdout_tail = truncate_tail_text(cleaned_stdout, stdout_line_budget, stdout_char_budget)
    return f"{stderr_header}{stderr_tail}{stdout_header}{stdout_tail}"


def split_tail_budget(first_size: int, second_size: int, total_budget: int) -> tuple[int, int]:
    half_budget = total_budget // 2
    if first_size <= half_budget:
        return first_size, total_budget - first_size
    if second_size <= half_budget:
        return total_budget - second_size, second_size
    first_budget = half_budget
    second_budget = total_budget - half_budget
    return first_budget, second_budget


def truncate_tail_text(text: str, max_lines: int, max_chars: int) -> str:
    cleaned = text.strip()
    if cleaned == "" or max_lines <= 0 or max_chars <= 0:
        return ""
    lines = cleaned.splitlines()
    if len(lines) > max_lines:
        lines = lines[-max_lines:]
    joined = "\n".join(lines)
    if len(joined) > max_chars:
        return joined[-max_chars:]
    return joined


def verify_design_artifacts(worktree_path: Path, slice_id: str) -> None:
    design_relative_path = f".cw/slices/{slice_id}/design.md"
    require_non_empty_file(
        worktree_path,
        design_relative_path,
        "INVALID_DESIGN_ARTIFACTS",
        slice_id,
    )


def extract_design_summary(
    worktree_path: Path,
    slice_id: str,
    max_lines: int = DEFAULT_DESIGN_SUMMARY_MAX_LINES,
) -> str:
    design_path = worktree_path / ".cw" / "slices" / slice_id / "design.md"
    if not design_path.is_file():
        return ""
    try:
        raw_content = design_path.read_text(encoding="utf-8")
    except OSError:
        return ""

    visible_content = DETAILS_BLOCK_PATTERN.sub("", raw_content)
    visible_lines: list[str] = []
    for raw_line in visible_content.splitlines():
        stripped_line = raw_line.strip()
        if stripped_line != "":
            visible_lines.append(raw_line.rstrip())

    if len(visible_lines) <= max_lines:
        return "\n".join(visible_lines)

    truncated_lines = visible_lines[:max_lines]
    truncated_lines.append("... (truncated)")
    return "\n".join(truncated_lines)


def verify_build_artifacts(worktree_path: Path, slice_id: str) -> None:
    design_relative_path = f".cw/slices/{slice_id}/design.md"
    build_design_relative_path = f".cw/slices/{slice_id}/build-design.md"
    trace_relative_path = f".cw/slices/{slice_id}/trace.json"
    state_relative_path = ".cw/state.json"

    require_non_empty_file(
        worktree_path,
        design_relative_path,
        "INVALID_BUILD_ARTIFACTS",
        slice_id,
    )
    require_non_empty_file(
        worktree_path,
        build_design_relative_path,
        "INVALID_BUILD_ARTIFACTS",
        slice_id,
    )
    require_json_object_file(
        worktree_path,
        trace_relative_path,
        "INVALID_BUILD_ARTIFACTS",
        slice_id,
    )
    state_object = require_json_object_file(
        worktree_path,
        state_relative_path,
        "INVALID_BUILD_ARTIFACTS",
        slice_id,
    )
    verify_slice_completed_in_state(state_object, slice_id)


def tokenize_agent_command(command_template: str) -> list[str]:
    try:
        tokens = shlex.split(command_template)
    except ValueError as error:
        raise AgentContractError(
            "INVALID_AGENT_CMD",
            f"Invalid headless agent command syntax: {error}",
        ) from error
    return tokens


def validate_command_placeholders(tokens: list[str]) -> None:
    for token in tokens:
        matches = PLACEHOLDER_PATTERN.findall(token)
        for placeholder_name in matches:
            if placeholder_name not in ALLOWED_PLACEHOLDERS:
                raise AgentContractError(
                    "INVALID_AGENT_CMD",
                    f"Unsupported placeholder '{{{placeholder_name}}}' in headless agent command.",
                )


def render_command_tokens(tokens: list[str], invocation: AgentInvocation) -> list[str]:
    replacements = {
        "phase": invocation.phase.value,
        "slice_id": invocation.slice_id,
        "worktree": str(invocation.worktree_path),
    }
    rendered: list[str] = []
    for token in tokens:
        updated_token = token
        for placeholder_name, replacement_value in replacements.items():
            placeholder_text = "{" + placeholder_name + "}"
            updated_token = updated_token.replace(placeholder_text, replacement_value)
        rendered.append(updated_token)
    return rendered


def build_subprocess_environment(invocation: AgentInvocation) -> dict[str, str]:
    environment = os.environ.copy()
    environment["CW_LOOP_PHASE"] = invocation.phase.value
    environment["CW_LOOP_SLICE_ID"] = invocation.slice_id
    environment["CW_LOOP_WORKTREE"] = str(invocation.worktree_path)
    environment["CW_LOOP_RUN_BRANCH"] = invocation.run_branch
    environment["CW_LOOP_REPO_ROOT"] = str(invocation.repo_root)
    if invocation.feedback is not None and invocation.feedback.strip() != "":
        environment[FEEDBACK_ENV_VAR] = invocation.feedback.strip()
    else:
        environment.pop(FEEDBACK_ENV_VAR, None)

    if invocation.phase == AgentPhase.BUILD and invocation.failure_summary is not None:
        cleaned_summary = invocation.failure_summary.strip()
        if cleaned_summary != "":
            environment[FAILURE_SUMMARY_ENV_VAR] = cleaned_summary
        else:
            environment.pop(FAILURE_SUMMARY_ENV_VAR, None)
    else:
        environment.pop(FAILURE_SUMMARY_ENV_VAR, None)

    if invocation.phase == AgentPhase.MERGE_CONFLICT:
        environment[CONFLICT_FILES_ENV_VAR] = "\n".join(invocation.conflict_files)
        incoming_ids: list[str] = []
        for incoming_context in invocation.incoming_contexts:
            incoming_ids.append(incoming_context.slice_id)
        environment[INCOMING_SLICES_ENV_VAR] = ",".join(incoming_ids)
    else:
        environment.pop(CONFLICT_FILES_ENV_VAR, None)
        environment.pop(INCOMING_SLICES_ENV_VAR, None)
    return environment


def build_stdin_prompt(invocation: AgentInvocation) -> str:
    if invocation.phase == AgentPhase.MERGE_CONFLICT:
        return build_merge_conflict_prompt(invocation)

    slice_spec_path = f".cw/slices/{invocation.slice_id}/slice.md"
    if invocation.phase == AgentPhase.DESIGN:
        instruction = (
            f"Read {slice_spec_path} and current repository code/artifacts, "
            f"then produce .cw/slices/{invocation.slice_id}/design.md."
        )
    else:
        instruction = (
            f"Read .cw/slices/{invocation.slice_id}/design.md, implement and verify the slice, "
            f"produce .cw/slices/{invocation.slice_id}/build-design.md and "
            f".cw/slices/{invocation.slice_id}/trace.json, and mark "
            f"slices.{invocation.slice_id}.status as \"completed\" in .cw/state.json."
        )
    lines = [
        f"Phase: {invocation.phase.value}",
        f"Slice ID: {invocation.slice_id}",
        f"Slice Spec: {slice_spec_path}",
        "Instructions:",
        f"  - {instruction}",
    ]
    if invocation.phase == AgentPhase.DESIGN and invocation.feedback is not None:
        cleaned_feedback = invocation.feedback.strip()
        if cleaned_feedback != "":
            lines.append("Revision Feedback:")
            lines.append(f"  {cleaned_feedback}")
            lines.append(
                f"Revise .cw/slices/{invocation.slice_id}/design.md to address the feedback above."
            )

    if invocation.phase == AgentPhase.BUILD and invocation.failure_summary is not None:
        cleaned_summary = invocation.failure_summary.strip()
        if cleaned_summary != "":
            lines.append("Previous Build Failure Summary:")
            for summary_line in cleaned_summary.splitlines():
                lines.append(f"  {summary_line}")
            lines.append(
                "Fix the failure above, complete the implementation and verification, "
                "and ensure all required CW artifacts are valid."
            )
    return "\n".join(lines) + "\n"


def build_merge_conflict_prompt(invocation: AgentInvocation) -> str:
    current_design_path = invocation.worktree_path / ".cw" / "slices" / invocation.slice_id / "design.md"
    current_build_path = invocation.worktree_path / ".cw" / "slices" / invocation.slice_id / "build-design.md"
    current_design_text = read_bounded_visible_text(current_design_path)
    current_build_text = read_bounded_visible_text(current_build_path)

    lines = [
        f"Phase: {invocation.phase.value}",
        f"Slice ID: {invocation.slice_id}",
        f"Run Branch: {invocation.run_branch}",
        "Conflicted Files:",
    ]
    for conflict_file in invocation.conflict_files:
        lines.append(f"  - {conflict_file}")

    lines.append(f"Current Slice Context ({invocation.slice_id}):")
    lines.append(f"  [design.md]: {current_design_text}")
    lines.append(f"  [build-design.md]: {current_build_text}")

    lines.append("Incoming Conflicting Slice(s) on Run Branch:")
    if len(invocation.incoming_contexts) == 0:
        lines.append("  - (none identified)")
    else:
        for incoming_context in invocation.incoming_contexts:
            incoming_design = format_bounded_visible_text(incoming_context.design_markdown)
            incoming_build = format_bounded_visible_text(incoming_context.build_design_markdown)
            lines.append(f"  - {incoming_context.slice_id}:")
            lines.append(f"    [design.md]: {incoming_design}")
            lines.append(f"    [build-design.md]: {incoming_build}")

    lines.append("Instructions:")
    lines.append(
        "  - Resolve all Git merge conflicts in the worktree while preserving the intended behavior of both slices."
    )
    lines.append(
        "  - Remove all conflict markers (<<<<<<<, =======, >>>>>>>) and ensure all CW artifacts remain valid."
    )
    return "\n".join(lines) + "\n"


def read_bounded_visible_text(file_path: Path) -> str:
    if not file_path.is_file():
        return "(not available)"
    try:
        raw_content = file_path.read_text(encoding="utf-8")
    except OSError:
        return "(not available)"
    return format_bounded_visible_text(raw_content)


def format_bounded_visible_text(raw_content: str) -> str:
    visible_content = DETAILS_BLOCK_PATTERN.sub("", raw_content).strip()
    if visible_content == "":
        return "(not available)"
    if len(visible_content) > MAX_CONFLICT_CONTEXT_CHARS:
        return visible_content[:MAX_CONFLICT_CONTEXT_CHARS]
    return visible_content


def collect_reverification_test_commands(
    repo_root: Path,
    slice_head_sha: str,
    slice_id: str,
    current_run_head: str,
    incoming_slice_ids: tuple[str, ...],
) -> tuple[str, ...]:
    slice_state_object = read_json_object_from_commit(repo_root, slice_head_sha, STATE_JSON_RELATIVE_PATH)
    current_commands = extract_test_commands_from_state(slice_state_object, slice_id)
    if len(current_commands) == 0:
        raise AgentContractError(
            "MERGE_REVERIFY_FAILED",
            f"Slice '{slice_id}' is missing non-empty build.test_commands in {STATE_JSON_RELATIVE_PATH}.",
        )

    ordered_commands: list[str] = []
    seen_commands: set[str] = set()
    for command in current_commands:
        if command not in seen_commands:
            seen_commands.add(command)
            ordered_commands.append(command)

    if len(incoming_slice_ids) > 0:
        upstream_state_object = read_json_object_from_commit(
            repo_root,
            current_run_head,
            STATE_JSON_RELATIVE_PATH,
        )
        for incoming_slice_id in incoming_slice_ids:
            upstream_commands = extract_test_commands_from_state(upstream_state_object, incoming_slice_id)
            for command in upstream_commands:
                if command not in seen_commands:
                    seen_commands.add(command)
                    ordered_commands.append(command)

    return tuple(ordered_commands)


def extract_test_commands_from_state(
    state_object: dict[str, object] | None,
    slice_id: str,
) -> tuple[str, ...]:
    if state_object is None:
        return ()
    raw_slices = state_object.get("slices")
    if not isinstance(raw_slices, dict):
        return ()
    raw_slice_entry = raw_slices.get(slice_id)
    if not isinstance(raw_slice_entry, dict):
        return ()
    raw_build_entry = raw_slice_entry.get("build")
    if not isinstance(raw_build_entry, dict):
        return ()
    raw_commands = raw_build_entry.get("test_commands")
    if not isinstance(raw_commands, list):
        return ()

    cleaned_commands: list[str] = []
    for raw_command in raw_commands:
        if not isinstance(raw_command, str):
            return ()
        cleaned_command = raw_command.strip()
        if cleaned_command == "":
            return ()
        cleaned_commands.append(cleaned_command)
    return tuple(cleaned_commands)


def run_slice_verification_tests(
    worktree_path: Path,
    slice_id: str,
    test_commands: tuple[str, ...],
    log_path: Path | None = None,
) -> None:
    if len(test_commands) == 0:
        raise AgentContractError(
            "MERGE_REVERIFY_FAILED",
            f"Slice '{slice_id}' has no re-verification test commands to run.",
        )

    for test_command in test_commands:
        completed = subprocess.run(
            test_command,
            shell=True,
            cwd=str(worktree_path),
            capture_output=True,
            text=True,
            check=False,
        )
        append_verification_log_entry(
            log_path=log_path,
            slice_id=slice_id,
            test_command=test_command,
            stdout_text=completed.stdout,
            stderr_text=completed.stderr,
            exit_code=completed.returncode,
        )
        if completed.returncode != 0:
            failure_detail = format_agent_failure_detail(completed.stderr, completed.stdout)
            if failure_detail != "":
                detail_suffix = f": {failure_detail}"
            else:
                detail_suffix = ""
            raise AgentContractError(
                "MERGE_REVERIFY_FAILED",
                (
                    f"Re-verification test command failed for slice '{slice_id}' "
                    f"after conflict resolution (exit code {completed.returncode}): {test_command}{detail_suffix}"
                ),
            )


def append_verification_log_entry(
    log_path: Path | None,
    slice_id: str,
    test_command: str,
    stdout_text: str,
    stderr_text: str,
    exit_code: int,
) -> None:
    if log_path is None:
        return
    log_path.parent.mkdir(parents=True, exist_ok=True)
    timestamp_iso = datetime.now(timezone.utc).isoformat()
    log_block = (
        f"=== [{timestamp_iso}] phase=merge_reverify slice={slice_id} ===\n"
        f"--- command ---\n"
        f"{test_command}\n"
        f"--- stdout ---\n"
        f"{stdout_text}\n"
        f"--- stderr ---\n"
        f"{stderr_text}\n"
        f"--- exit_code={exit_code} ---\n"
    )
    with log_path.open("a", encoding="utf-8") as log_handle:
        log_handle.write(log_block)


def require_non_empty_file(
    worktree_path: Path,
    relative_path: str,
    error_code: str,
    slice_id: str,
) -> None:
    target_path = worktree_path / relative_path
    if not target_path.is_file():
        raise AgentContractError(
            error_code,
            f"Slice '{slice_id}' missing required non-empty {relative_path}.",
        )
    try:
        content = target_path.read_text(encoding="utf-8")
    except OSError as error:
        raise AgentContractError(
            error_code,
            f"Slice '{slice_id}' could not read {relative_path}: {error}",
        ) from error
    if content.strip() == "":
        raise AgentContractError(
            error_code,
            f"Slice '{slice_id}' missing required non-empty {relative_path}.",
        )


def require_json_object_file(
    worktree_path: Path,
    relative_path: str,
    error_code: str,
    slice_id: str,
) -> dict[str, object]:
    target_path = worktree_path / relative_path
    if not target_path.is_file():
        raise AgentContractError(
            error_code,
            f"Slice '{slice_id}' missing required JSON object file {relative_path}.",
        )
    try:
        raw_text = target_path.read_text(encoding="utf-8")
        parsed_value = json.loads(raw_text)
    except (OSError, json.JSONDecodeError) as error:
        raise AgentContractError(
            error_code,
            f"Slice '{slice_id}' has invalid JSON in {relative_path}: {error}",
        ) from error
    if not isinstance(parsed_value, dict):
        raise AgentContractError(
            error_code,
            f"Slice '{slice_id}' expected a JSON object in {relative_path}.",
        )
    return parsed_value


def verify_slice_completed_in_state(state_object: dict[str, object], slice_id: str) -> None:
    raw_slices = state_object.get("slices")
    if not isinstance(raw_slices, dict):
        raise AgentContractError(
            "INVALID_BUILD_ARTIFACTS",
            f"Slice '{slice_id}' expected object field 'slices' in .cw/state.json.",
        )

    raw_entry = raw_slices.get(slice_id)
    if not isinstance(raw_entry, dict):
        raise AgentContractError(
            "INVALID_BUILD_ARTIFACTS",
            f"Slice '{slice_id}' missing entry 'slices.{slice_id}' in .cw/state.json.",
        )

    raw_status = raw_entry.get("status")
    if not isinstance(raw_status, str):
        raise AgentContractError(
            "INVALID_BUILD_ARTIFACTS",
            f"Slice '{slice_id}' missing string field 'slices.{slice_id}.status' in .cw/state.json.",
        )

    normalized_status = raw_status.strip().lower()
    if normalized_status not in COMPLETED_STATUSES:
        raise AgentContractError(
            "INVALID_BUILD_ARTIFACTS",
            (
                f"Slice '{slice_id}' status in .cw/state.json is '{raw_status}'; "
                "expected 'completed' or 'done'."
            ),
        )
