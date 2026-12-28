from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from cw_loop.agent import AgentContractError, resolve_agent_command
from cw_loop.checkpoint import (
    CheckpointError,
    RunStatus,
    is_run_currently_locked,
    list_runs_readonly,
)
from cw_loop.git_ops import GitOperationError
from cw_loop.runner import (
    BuildDecision,
    BuildDecisionAction,
    BuildInterruptContext,
    DesignDecision,
    DesignDecisionAction,
    DesignInterruptContext,
    RunResult,
    resume_run,
    run_loop,
)
from cw_loop.scope import (
    RunScope,
    ScopeValidationError,
    SliceClassification,
    apply_user_skips,
    build_run_scope,
    resolve_git_repository_root,
)
from cw_loop.summary import (
    format_run_list,
    format_run_status,
    format_run_summary,
    inspect_run_status,
)

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_CANCELLED = 2

CLASSIFICATION_LABELS = {
    SliceClassification.PENDING: "[pending]",
    SliceClassification.COMPLETED_SKIP: "[completed -> auto-skip]",
    SliceClassification.USER_SKIP: "[user-skip]",
    SliceClassification.SUSPECTED_COMPLETED: "[suspected completed]",
}


def cli_entry() -> None:
    sys.exit(main())


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_argument_parser()
    try:
        parsed_args = parser.parse_args(argv)
    except SystemExit as exit_signal:
        if isinstance(exit_signal.code, int):
            return exit_signal.code
        return EXIT_ERROR

    repo_path = Path(parsed_args.repo)

    if parsed_args.command == "resume":
        return execute_resume_command(
            repo_path=repo_path,
            run_id=parsed_args.run_id,
            cli_agent_cmd=parsed_args.agent_cmd,
        )

    if parsed_args.command == "status":
        return execute_status_command(
            repo_path=repo_path,
            run_id=parsed_args.run_id,
            show_all=parsed_args.all,
        )

    try:
        scope = build_run_scope(repo_path, skip_ids=parsed_args.skip)
    except ScopeValidationError as error:
        print(f"Error [{error.code}]: {error.message}", file=sys.stderr)
        return EXIT_ERROR

    print(format_scope_preview(scope))

    if parsed_args.command == "plan":
        return EXIT_OK

    queued_ids = scope.queued_ids()
    if len(queued_ids) == 0:
        print("No queued slices remain.")
        return EXIT_OK

    try:
        agent_cmd = resolve_agent_command(parsed_args.agent_cmd)
    except AgentContractError as error:
        print(f"Error [{error.code}]: {error.message}", file=sys.stderr)
        return EXIT_ERROR

    if parsed_args.yes:
        print(f"Scope confirmed: {len(queued_ids)} slice(s) queued for execution.")
        confirmed_scope: RunScope | None = scope
    else:
        confirmed_scope = run_interactive_confirmation(scope)
        if confirmed_scope is None:
            return EXIT_CANCELLED

    confirmed_queued_ids = confirmed_scope.queued_ids()
    if len(confirmed_queued_ids) == 0:
        return EXIT_OK

    try:
        result = run_loop(
            confirmed_scope,
            agent_cmd,
            on_design_interrupt=prompt_design_decision,
            on_build_interrupt=prompt_build_decision,
            on_event=print,
        )
    except (GitOperationError, CheckpointError) as error:
        print(f"Error [{error.code}]: {error.message}", file=sys.stderr)
        return EXIT_ERROR

    return render_run_outcome(result, repo_path)


def execute_resume_command(
    repo_path: Path,
    run_id: str | None,
    cli_agent_cmd: str | None,
) -> int:
    try:
        result = resume_run(
            repo_root=repo_path,
            on_design_interrupt=prompt_design_decision,
            on_build_interrupt=prompt_build_decision,
            run_id=run_id,
            cli_agent_cmd=cli_agent_cmd,
            on_event=print,
        )
    except (ScopeValidationError, CheckpointError, GitOperationError, AgentContractError) as error:
        print(f"Error [{error.code}]: {error.message}", file=sys.stderr)
        return EXIT_ERROR

    return render_run_outcome(result, repo_path)


def execute_status_command(
    repo_path: Path,
    run_id: str | None,
    show_all: bool,
) -> int:
    if show_all and run_id is not None:
        print("Error: --all and run_id cannot be used together.", file=sys.stderr)
        return EXIT_CANCELLED

    try:
        repo_root = resolve_git_repository_root(repo_path)
        all_runs = list_runs_readonly(repo_root)
        if show_all:
            if len(all_runs) == 0:
                print("No recorded runs found for this repository.")
                return EXIT_OK
            active_run_ids = frozenset(
                run_state.run_id
                for run_state in all_runs
                if is_run_currently_locked(repo_root, run_state.run_id)
            )
            print(format_run_list(all_runs, repo_root, active_run_ids))
            return EXIT_OK

        snapshot = inspect_run_status(repo_root, run_id)
    except (ScopeValidationError, CheckpointError) as error:
        print(f"Error [{error.code}]: {error.message}", file=sys.stderr)
        return EXIT_ERROR

    if snapshot is None:
        print("No recorded runs found for this repository.")
        return EXIT_OK

    print(format_run_status(snapshot, repo_path, len(all_runs)))
    return EXIT_OK


def render_run_outcome(result: RunResult, repo_path: Path) -> int:
    merged_count = len(result.completed_slices)
    total_slices = result.total_slices

    if result.status == RunStatus.PAUSED:
        if len(result.failed_slices) > 0:
            failed_text = ", ".join(result.failed_slices)
            if len(result.blocked_slices) > 0:
                blocked_text = ", ".join(result.blocked_slices)
            else:
                blocked_text = "none"
            print(
                f"Run paused ({result.run_id}): {merged_count}/{total_slices} completed, "
                f"{len(result.failed_slices)} failed ({failed_text}), "
                f"{len(result.blocked_slices)} blocked ({blocked_text}).\n"
                f"Resume later with:\n"
                f"  cw-loop resume --repo {repo_path} {result.run_id}"
            )
            return EXIT_OK

        print(
            f"Run paused ({result.run_id}). Resume later with:\n"
            f"  cw-loop resume --repo {repo_path} {result.run_id}"
        )
        return EXIT_OK

    summary_text = build_terminal_summary_text(repo_path, result.run_id)

    if result.status == RunStatus.ABORTED:
        headline = (
            f"Run aborted on {result.run_branch} "
            f"({merged_count}/{total_slices} slice(s) merged; temporary worktree cleaned up)."
        )
        if summary_text != "":
            print(f"{headline}\n\n{summary_text}")
        else:
            print(headline)
        return EXIT_CANCELLED

    headline = (
        f"Run completed: {merged_count}/{total_slices} slice(s) merged into "
        f"{result.run_branch} (main branch untouched)."
    )
    if summary_text != "":
        print(f"{headline}\n\n{summary_text}")
    else:
        print(headline)
    return EXIT_OK


def build_terminal_summary_text(repo_path: Path, run_id: str) -> str:
    try:
        repo_root = resolve_git_repository_root(repo_path)
        snapshot = inspect_run_status(repo_root, run_id)
    except (ScopeValidationError, CheckpointError):
        return ""
    if snapshot is None or snapshot.summary_report is None:
        return ""
    return format_run_summary(snapshot.summary_report)


def prompt_build_decision(context: BuildInterruptContext) -> BuildDecision:
    if len(context.blocked_downstream) > 0:
        blocked_text = ", ".join(context.blocked_downstream)
    else:
        blocked_text = "none"

    print("")
    print(f"--- Build Failure Interrupt: {context.slice_id} ---")
    if context.log_path is not None:
        print(f"Log file: {context.log_path}")
    print(f"Attempts: {context.build_attempts}")
    print(f"Failure summary: {context.failure_summary}")
    print(f"Blocked downstream slices: {blocked_text}")

    prompt_text = (
        "Decision [t] retry / [s] skip / [d] defer (continue independent slices) / "
        "[x] abort / [q] quit & save: "
    )

    while True:
        try:
            raw_input = input(prompt_text)
        except (EOFError, KeyboardInterrupt):
            print("")
            return BuildDecision(action=BuildDecisionAction.QUIT)

        command_token = raw_input.strip().lower()
        if command_token == "t" or command_token == "retry":
            return BuildDecision(action=BuildDecisionAction.RETRY)
        if command_token == "s" or command_token == "skip":
            return BuildDecision(action=BuildDecisionAction.SKIP)
        if command_token == "d" or command_token == "defer":
            return BuildDecision(action=BuildDecisionAction.DEFER)
        if command_token == "x" or command_token == "abort":
            return BuildDecision(action=BuildDecisionAction.ABORT)
        if command_token == "q" or command_token == "quit":
            return BuildDecision(action=BuildDecisionAction.QUIT)

        print("Invalid input. Enter t, s, d, x, or q.")


def prompt_design_decision(context: DesignInterruptContext) -> DesignDecision:
    print("")
    print(f"--- Design Interrupt: {context.slice_id} ---")
    print(f"Design file: {context.design_file_path}")
    if context.log_path is not None:
        print(f"Log file: {context.log_path}")
    if context.last_error is not None:
        print(f"Last error: {context.last_error}")
    if context.design_summary != "":
        print("Summary:")
        for line in context.design_summary.splitlines():
            print(f"  {line}")
    print("Edit design.md directly on disk, then enter 'a' to re-validate and approve.")

    prompt_text = (
        "Decision [a] approve / [r <feedback>] revise / [t] retry / "
        "[s] skip / [x] abort / [q] quit & save: "
    )

    while True:
        try:
            raw_input = input(prompt_text)
        except (EOFError, KeyboardInterrupt):
            print("")
            return DesignDecision(action=DesignDecisionAction.QUIT)

        cleaned = raw_input.strip()
        if cleaned == "":
            print("Invalid input. Enter a, r <feedback>, t, s, x, or q.")
            continue

        parts = cleaned.split(maxsplit=1)
        command_token = parts[0].lower()

        if command_token == "a" or command_token == "approve":
            return DesignDecision(action=DesignDecisionAction.APPROVE)

        if command_token == "r" or command_token == "revise":
            if len(parts) < 2 or parts[1].strip() == "":
                print("Revision feedback is required. Usage: r <feedback>")
                continue
            return DesignDecision(action=DesignDecisionAction.REVISE, feedback=parts[1].strip())

        if command_token == "t" or command_token == "retry":
            return DesignDecision(action=DesignDecisionAction.RETRY)

        if command_token == "s" or command_token == "skip":
            return DesignDecision(action=DesignDecisionAction.SKIP)

        if command_token == "x" or command_token == "abort":
            return DesignDecision(action=DesignDecisionAction.ABORT)

        if command_token == "q" or command_token == "quit":
            return DesignDecision(action=DesignDecisionAction.QUIT)

        print("Invalid input. Enter a, r <feedback>, t, s, x, or q.")


def build_argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cw-loop",
        description="Deterministic outer-loop orchestrator for Comprehension-Workflow.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    plan_parser = subparsers.add_parser(
        "plan",
        help="Validate repository and preview execution scope without running.",
    )
    plan_parser.add_argument(
        "--repo",
        default=".",
        help="Path to the target Git repository root (default: .).",
    )
    plan_parser.add_argument(
        "--skip",
        action="append",
        default=[],
        metavar="SLICE_ID",
        help="Manually skip a slice ID (repeatable).",
    )

    run_parser = subparsers.add_parser(
        "run",
        help="Validate, preview, confirm scope, and run slices with design approval interrupts.",
    )
    run_parser.add_argument(
        "--repo",
        default=".",
        help="Path to the target Git repository root (default: .).",
    )
    run_parser.add_argument(
        "--skip",
        action="append",
        default=[],
        metavar="SLICE_ID",
        help="Manually skip a slice ID (repeatable).",
    )
    run_parser.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="Skip pre-flight scope confirmation prompt (design interrupts remain mandatory).",
    )
    run_parser.add_argument(
        "--agent-cmd",
        default=None,
        metavar="COMMAND",
        help="Headless Coding Agent command template (falls back to CW_LOOP_AGENT_CMD).",
    )

    resume_parser = subparsers.add_parser(
        "resume",
        help="Resume a paused or interrupted Run from its persisted checkpoint.",
    )
    resume_parser.add_argument(
        "run_id",
        nargs="?",
        default=None,
        help="Optional Run ID to resume (defaults to the most recent resumable Run).",
    )
    resume_parser.add_argument(
        "--repo",
        default=".",
        help="Path to the target Git repository root (default: .).",
    )
    resume_parser.add_argument(
        "--agent-cmd",
        default=None,
        metavar="COMMAND",
        help="Override headless Coding Agent command template for this resume session.",
    )

    status_parser = subparsers.add_parser(
        "status",
        help="Read-only status view for active, paused, or historical Runs and Run Summary.",
    )
    status_parser.add_argument(
        "run_id",
        nargs="?",
        default=None,
        help="Optional Run ID to inspect (defaults to the most recently updated Run).",
    )
    status_parser.add_argument(
        "--repo",
        default=".",
        help="Path to the target Git repository root (default: .).",
    )
    status_parser.add_argument(
        "--all",
        action="store_true",
        help="List all recorded Runs for this repository (cannot be combined with run_id).",
    )
    return parser


def format_scope_preview(scope: RunScope) -> str:
    lines: list[str] = [f"Run Scope Preview ({scope.repo_root})"]
    lines.append("-" * 60)

    slice_width = len("Slice ID")
    status_width = len("Status")
    for planned_slice in scope.ordered_slices:
        if len(planned_slice.slice_id) > slice_width:
            slice_width = len(planned_slice.slice_id)
        label = CLASSIFICATION_LABELS[planned_slice.classification]
        if len(label) > status_width:
            status_width = len(label)

    header = f"{'Order':<6} {('Slice ID').ljust(slice_width)}  {('Status').ljust(status_width)}  Blocked By"
    lines.append(header)

    auto_skip_count = 0
    user_skip_count = 0
    suspected_count = 0
    queued_count = 0

    for index, planned_slice in enumerate(scope.ordered_slices, start=1):
        label = CLASSIFICATION_LABELS[planned_slice.classification]
        if len(planned_slice.blocked_by) > 0:
            blocked_by_text = ", ".join(planned_slice.blocked_by)
        else:
            blocked_by_text = "-"
        row = f"{index:<6} {planned_slice.slice_id.ljust(slice_width)}  {label.ljust(status_width)}  {blocked_by_text}"
        lines.append(row)

        if planned_slice.classification == SliceClassification.COMPLETED_SKIP:
            auto_skip_count += 1
        elif planned_slice.classification == SliceClassification.USER_SKIP:
            user_skip_count += 1
        elif planned_slice.classification == SliceClassification.SUSPECTED_COMPLETED:
            suspected_count += 1
            queued_count += 1
        else:
            queued_count += 1

    if len(scope.warnings) > 0:
        lines.append("")
        for warning in scope.warnings:
            lines.append(f"Warning: {warning}")

    lines.append("")
    summary = (
        f"Summary: {len(scope.ordered_slices)} slice(s) total | "
        f"{queued_count} queued | "
        f"{auto_skip_count} auto-skip | "
        f"{user_skip_count} user-skip | "
        f"{suspected_count} suspected completed (kept queued by default)"
    )
    lines.append(summary)
    return "\n".join(lines)


def run_interactive_confirmation(initial_scope: RunScope) -> RunScope | None:
    current_scope = initial_scope
    while True:
        queued_count = len(current_scope.queued_ids())
        if queued_count == 0:
            print("No queued slices remain.")
            return current_scope

        prompt = (
            f"Proceed with the {queued_count} queued slice(s)? "
            "[y] confirm / [s <slice-id>] skip / [n] cancel: "
        )
        try:
            raw_answer = input(prompt)
        except EOFError:
            print("Aborted: no confirmation received.")
            return None

        answer = raw_answer.strip()
        lowered = answer.lower()

        if lowered == "y" or lowered == "yes":
            print(f"Scope confirmed: {queued_count} slice(s) queued for execution.")
            return current_scope

        if lowered == "n" or lowered == "no" or lowered == "q" or lowered == "quit":
            print("Cancelled by user.")
            return None

        skip_target = parse_skip_command(answer)
        if skip_target is not None:
            current_scope = handle_interactive_skip(current_scope, skip_target)
            continue

        print("Invalid input. Enter 'y' to confirm, 's <slice-id>' to skip, or 'n' to cancel.")


def parse_skip_command(answer: str) -> str | None:
    parts = answer.split(maxsplit=1)
    if len(parts) != 2:
        return None
    command_token = parts[0].lower()
    if command_token == "s" or command_token == "skip":
        target = parts[1].strip()
        if target != "":
            return target
    return None


def handle_interactive_skip(scope: RunScope, slice_id: str) -> RunScope:
    try:
        updated_scope = apply_user_skips(scope, [slice_id])
    except ScopeValidationError as error:
        print(f"Invalid slice ID: {error.message}")
        return scope

    print(f"Added {slice_id} to the skip list.")
    print(format_scope_preview(updated_scope))
    return updated_scope


if __name__ == "__main__":
    cli_entry()
