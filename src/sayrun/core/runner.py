"""Stage 1 single-command coordinator: capture -> propose -> policy -> confirm -> execute -> log."""

from __future__ import annotations

import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO

from sayrun.adapters.executor import (
    ApprovedExecutionToken,
    ExecutionError,
    execute_approved_action,
)
from sayrun.adapters.gemini import ProposalError, propose_single_action
from sayrun.adapters.screenshot import capture_downscaled_screenshot
from sayrun.core.schemas import ExecutionStatus, ProposedAction, ScreenCapture
from sayrun.observability.action_logger import DEFAULT_LOG_PATH, append_action_log
from sayrun.safety.confirmation import (
    evaluate_policy,
    format_proposal_for_terminal,
    request_user_confirmation,
)


@dataclass(frozen=True, slots=True)
class SingleCommandResult:
    """Outcome of a single Stage 1 command execution."""

    proposed_action: ProposedAction | None
    approved: bool
    execution_status: ExecutionStatus
    command_to_proposal_ms: float
    exit_code: int
    error: str | None = None


def run_single_command(
    command: str,
    *,
    capture_fn: Callable[[], ScreenCapture] = capture_downscaled_screenshot,
    propose_fn: Callable[[str, ScreenCapture], ProposedAction] = propose_single_action,
    confirm_fn: Callable[..., bool] = request_user_confirmation,
    execute_fn: Callable[..., None] = execute_approved_action,
    input_fn: Callable[[str], str] = input,
    output_stream: TextIO | None = None,
    error_stream: TextIO | None = None,
    log_path: Path | str = DEFAULT_LOG_PATH,
) -> SingleCommandResult:
    """Process exactly one typed command and at most one user-approved action."""
    out = output_stream if output_stream is not None else sys.stdout
    err = error_stream if error_stream is not None else sys.stderr

    cleaned = command.strip()
    if not cleaned:
        err.write("Error: Command cannot be empty.\n")
        err.flush()
        return SingleCommandResult(
            proposed_action=None,
            approved=False,
            execution_status="proposal_failed",
            command_to_proposal_ms=0.0,
            exit_code=2,
            error="Empty command.",
        )

    started_at = time.perf_counter()
    try:
        screenshot = capture_fn()
        proposal = propose_fn(cleaned, screenshot)
    except (ProposalError, RuntimeError, ValueError, OSError) as exc:
        elapsed_ms = (time.perf_counter() - started_at) * 1000.0
        error_msg = str(exc) or type(exc).__name__
        append_action_log(
            proposed_action=None,
            approved=False,
            execution_status="proposal_failed",
            command_to_proposal_ms=elapsed_ms,
            log_path=log_path,
            error=error_msg,
        )
        err.write(f"Action proposal failed closed: {error_msg}\n")
        err.flush()
        return SingleCommandResult(
            proposed_action=None,
            approved=False,
            execution_status="proposal_failed",
            command_to_proposal_ms=elapsed_ms,
            exit_code=1,
            error=error_msg,
        )

    command_to_proposal_ms = (time.perf_counter() - started_at) * 1000.0

    # Enforce local non-bypassable policy BEFORE asking the user to approve.
    decision = evaluate_policy(proposal)
    if not decision.allowed:
        out.write(format_proposal_for_terminal(proposal) + "\n")
        out.flush()
        reason = decision.reason or "Blocked by local safety policy."
        err.write(f"{reason}\n")
        err.flush()
        append_action_log(
            proposed_action=proposal,
            approved=False,
            execution_status="blocked_by_policy",
            command_to_proposal_ms=command_to_proposal_ms,
            log_path=log_path,
            error=reason,
        )
        return SingleCommandResult(
            proposed_action=proposal,
            approved=False,
            execution_status="blocked_by_policy",
            command_to_proposal_ms=command_to_proposal_ms,
            exit_code=1,
            error=reason,
        )

    approved = bool(
        confirm_fn(
            proposal,
            input_fn=input_fn,
            output_stream=out,
        )
    )

    if not approved:
        out.write("Action DENIED. Nothing was executed.\n")
        out.flush()
        append_action_log(
            proposed_action=proposal,
            approved=False,
            execution_status="denied",
            command_to_proposal_ms=command_to_proposal_ms,
            log_path=log_path,
        )
        return SingleCommandResult(
            proposed_action=proposal,
            approved=False,
            execution_status="denied",
            command_to_proposal_ms=command_to_proposal_ms,
            exit_code=0,
        )

    try:
        execute_fn(
            proposal,
            token=ApprovedExecutionToken(approved=True),
            screenshot=screenshot,
        )
    except (ExecutionError, PermissionError, RuntimeError, ValueError, OSError) as exc:
        error_msg = str(exc) or type(exc).__name__
        err.write(f"Execution failed: {error_msg}\n")
        err.flush()
        append_action_log(
            proposed_action=proposal,
            approved=True,
            execution_status="execution_failed",
            command_to_proposal_ms=command_to_proposal_ms,
            log_path=log_path,
            error=error_msg,
        )
        return SingleCommandResult(
            proposed_action=proposal,
            approved=True,
            execution_status="execution_failed",
            command_to_proposal_ms=command_to_proposal_ms,
            exit_code=1,
            error=error_msg,
        )

    out.write(
        f"Action executed ({proposal.action}) | proposal latency: "
        f"{command_to_proposal_ms:.1f} ms\n"
    )
    out.flush()
    append_action_log(
        proposed_action=proposal,
        approved=True,
        execution_status="executed",
        command_to_proposal_ms=command_to_proposal_ms,
        log_path=log_path,
    )
    return SingleCommandResult(
        proposed_action=proposal,
        approved=True,
        execution_status="executed",
        command_to_proposal_ms=command_to_proposal_ms,
        exit_code=0,
    )
