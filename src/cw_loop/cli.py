from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from cw_loop.scope import (
    RunScope,
    ScopeValidationError,
    SliceClassification,
    apply_user_skips,
    build_run_scope,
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

    if parsed_args.yes:
        print(f"Scope confirmed: {len(queued_ids)} slice(s) queued for execution.")
        return EXIT_OK

    return run_interactive_confirmation(scope)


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
        help="Validate, preview, and confirm execution scope.",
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
        help="Skip interactive prompt and confirm the current queued scope.",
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


def run_interactive_confirmation(initial_scope: RunScope) -> int:
    current_scope = initial_scope
    while True:
        queued_count = len(current_scope.queued_ids())
        if queued_count == 0:
            print("No queued slices remain.")
            return EXIT_OK

        prompt = (
            f"Proceed with the {queued_count} queued slice(s)? "
            "[y] confirm / [s <slice-id>] skip / [n] cancel: "
        )
        try:
            raw_answer = input(prompt)
        except EOFError:
            print("Aborted: no confirmation received.")
            return EXIT_CANCELLED

        answer = raw_answer.strip()
        lowered = answer.lower()

        if lowered == "y" or lowered == "yes":
            print(f"Scope confirmed: {queued_count} slice(s) queued for execution.")
            return EXIT_OK

        if lowered == "n" or lowered == "no" or lowered == "q" or lowered == "quit":
            print("Cancelled by user.")
            return EXIT_CANCELLED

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
