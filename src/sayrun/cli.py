"""CLI argument parsing and entry handler for `python -m sayrun`."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TextIO

from sayrun.adapters.executor import execute_approved_action
from sayrun.adapters.gemini import propose_single_action
from sayrun.adapters.screenshot import capture_downscaled_screenshot
from sayrun.core.runner import run_single_command
from sayrun.core.schemas import ProposedAction, ScreenCapture
from sayrun.observability.action_logger import DEFAULT_LOG_PATH
from sayrun.safety.confirmation import request_user_confirmation


def build_parser() -> argparse.ArgumentParser:
    """Create the Stage 1 CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="python -m sayrun",
        description="SayRun Stage 1 — Typed command + single approved action.",
    )
    parser.add_argument(
        "command",
        nargs="*",
        help="Single typed desktop command (e.g., \"Open Notepad\"). Prompts once if omitted.",
    )
    parser.add_argument(
        "--model",
        default=None,
        help="Optional Gemini model override (defaults to SAYRUN_GEMINI_MODEL or gemini-2.5-flash).",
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
    """Run SayRun's single-command Stage 1 CLI and return an OS exit code."""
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

    def _propose(cmd: str, capture: ScreenCapture) -> ProposedAction:
        return propose_single_action(cmd, capture, model=args.model)

    result = run_single_command(
        raw_command,
        capture_fn=capture_downscaled_screenshot,
        propose_fn=_propose,
        confirm_fn=request_user_confirmation,
        execute_fn=execute_approved_action,
        input_fn=input_fn,
        output_stream=out,
        error_stream=err,
        log_path=args.log_path,
    )
    return result.exit_code
