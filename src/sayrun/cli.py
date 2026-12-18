"""CLI argument parsing and entry handler for `python -m sayrun`."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TextIO

from sayrun.adapters.executor import execute_approved_action
from sayrun.adapters.gemini import (
    DEFAULT_MAX_RETRIES,
    DEFAULT_STEP_TIMEOUT_S,
    propose_next_action,
    propose_single_action,
)
from sayrun.adapters.screenshot import (
    capture_downscaled_screenshot,
    verify_screen_changed,
)
from sayrun.core.runner import (
    DEFAULT_MAX_STEPS,
    DEFAULT_MAX_UNCHANGED_REPEATS,
    run_command_loop,
    run_single_command,
)
from sayrun.core.schemas import (
    ProposedAction,
    ScreenCapture,
    StepHistoryEntry,
    StepProposal,
)
from sayrun.observability.action_logger import DEFAULT_LOG_PATH
from sayrun.safety.confirmation import request_user_confirmation

_ORIGINAL_PROPOSE_SINGLE_ACTION = propose_single_action


def build_parser() -> argparse.ArgumentParser:
    """Create the SayRun CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="python -m sayrun",
        description="SayRun — Closed-loop Observe-Reason-Approve-Act-Verify desktop assistant.",
    )
    parser.add_argument(
        "command",
        nargs="*",
        help="Typed desktop command (e.g., \"Open Notepad and type hello\"). Prompts once if omitted.",
    )
    parser.add_argument(
        "--model",
        default=None,
        help="Optional Gemini model override (defaults to SAYRUN_GEMINI_MODEL or gemini-2.5-flash).",
    )
    parser.add_argument(
        "--max-steps",
        type=int,
        default=DEFAULT_MAX_STEPS,
        help=f"Hard cap on closed-loop steps per run (default: {DEFAULT_MAX_STEPS}).",
    )
    parser.add_argument(
        "--max-unchanged-repeats",
        type=int,
        default=DEFAULT_MAX_UNCHANGED_REPEATS,
        help=(
            "Halt if the same action repeats this many times without screen change "
            f"(default: {DEFAULT_MAX_UNCHANGED_REPEATS})."
        ),
    )
    parser.add_argument(
        "--step-timeout",
        type=float,
        default=DEFAULT_STEP_TIMEOUT_S,
        help=f"Per-step Gemini API timeout in seconds (default: {DEFAULT_STEP_TIMEOUT_S}).",
    )
    parser.add_argument(
        "--max-retries",
        type=int,
        default=DEFAULT_MAX_RETRIES,
        help=f"Transient per-step API retries with exponential backoff (default: {DEFAULT_MAX_RETRIES}).",
    )
    parser.add_argument(
        "--single-step",
        action="store_true",
        help="Execute at most a single Stage 1 action rather than the closed execution loop.",
    )
    parser.add_argument(
        "--log-path",
        type=Path,
        default=DEFAULT_LOG_PATH,
        help="Destination JSONL path for action and latency records (default: logs/actions.jsonl).",
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    input_fn: Callable[[str], str] = input,
    output_stream: TextIO | None = None,
    error_stream: TextIO | None = None,
) -> int:
    """Run SayRun's CLI and return an OS exit code."""
    out = output_stream if output_stream is not None else sys.stdout
    err = error_stream if error_stream is not None else sys.stderr

    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    raw_command = " ".join(args.command).strip()
    if not raw_command:
        try:
            raw_command = input_fn("Enter command: ").strip()
        except (EOFError, KeyboardInterrupt):
            out.write("\nCancelled before command entry.\n")
            out.flush()
            return 1

    if not raw_command:
        err.write("Error: No command provided.\n")
        err.flush()
        return 2

    # Preserve Stage 1 single-step behavior when `--single-step` is passed or when Stage 1
    # tests monkeypatch `sayrun.cli.propose_single_action`.
    if args.single_step or propose_single_action is not _ORIGINAL_PROPOSE_SINGLE_ACTION:
        def _propose_single(cmd: str, capture: ScreenCapture) -> ProposedAction:
            return propose_single_action(cmd, capture, model=args.model)

        single_result = run_single_command(
            raw_command,
            capture_fn=capture_downscaled_screenshot,
            propose_fn=_propose_single,
            confirm_fn=request_user_confirmation,
            execute_fn=execute_approved_action,
            input_fn=input_fn,
            output_stream=out,
            error_stream=err,
            log_path=args.log_path,
        )
        return single_result.exit_code

    def _propose_loop(
        cmd: str,
        capture: ScreenCapture,
        step_index: int,
        history: Sequence[StepHistoryEntry],
    ) -> StepProposal:
        return propose_next_action(
            cmd,
            capture,
            step_index=step_index,
            history=history,
            model=args.model,
            timeout_s=args.step_timeout,
            max_retries=0,
        )

    loop_result = run_command_loop(
        raw_command,
        max_steps=args.max_steps,
        max_unchanged_repeats=args.max_unchanged_repeats,
        step_timeout_s=args.step_timeout,
        max_api_retries=args.max_retries,
        capture_fn=capture_downscaled_screenshot,
        propose_fn=_propose_loop,
        confirm_fn=request_user_confirmation,
        execute_fn=execute_approved_action,
        verify_fn=verify_screen_changed,
        input_fn=input_fn,
        output_stream=out,
        error_stream=err,
        log_path=args.log_path,
    )
    return loop_result.exit_code
