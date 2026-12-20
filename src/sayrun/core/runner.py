"""Stage 1 single-command and Stage 2 closed-loop Observe-Reason-Approve-Act-Verify runners."""

from __future__ import annotations

import inspect
import sys
import threading
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO

from sayrun.adapters.executor import (
    ApprovedExecutionToken,
    ExecutionError,
    execute_approved_action,
)
from sayrun.adapters.gemini import (
    DEFAULT_BACKOFF_BASE_S,
    DEFAULT_MAX_RETRIES,
    DEFAULT_STEP_TIMEOUT_S,
    ProposalError,
    invoke_with_retry_and_timeout,
    propose_next_action,
    propose_single_action,
)
from sayrun.adapters.screenshot import (
    capture_downscaled_screenshot,
    get_foreground_window_handle,
    restore_foreground_window,
    verify_screen_changed,
)
from sayrun.core.schemas import (
    ActionTarget,
    ExecutionStatus,
    FinalRunStatus,
    ProposedAction,
    ScreenCapture,
    StepHistoryEntry,
    StepProposal,
)
from sayrun.core.waits import wait_for_focus_change
from sayrun.observability.action_logger import (
    DEFAULT_LOG_PATH,
    append_action_log,
    append_security_event,
)
from sayrun.safety.confirmation import (
    evaluate_policy,
    format_proposal_for_terminal,
    request_user_confirmation,
)
from sayrun.safety.kill_switch import KillSwitch, KillSwitchTriggeredError
from sayrun.safety.password_guard import PasswordFieldBlockedError

DEFAULT_MAX_STEPS = 10
DEFAULT_MAX_UNCHANGED_REPEATS = 3
DEFAULT_VERIFY_DELAY_S = 0.2


@dataclass(frozen=True, slots=True)
class SingleCommandResult:
    """Outcome of a single Stage 1 command execution."""

    proposed_action: ProposedAction | None
    approved: bool
    execution_status: ExecutionStatus
    command_to_proposal_ms: float
    exit_code: int
    error: str | None = None


@dataclass(frozen=True, slots=True)
class StepRecord:
    """Detailed outcome of one closed-loop step."""

    step_index: int
    proposal: StepProposal | None
    approved: bool
    execution_status: ExecutionStatus
    screen_changed: bool | None
    proposal_latency_ms: float
    step_latency_ms: float
    error: str | None = None


@dataclass(frozen=True, slots=True)
class LoopRunResult:
    """Aggregate outcome of a Stage 2 closed-loop command run."""

    run_id: str
    final_status: FinalRunStatus
    steps: tuple[StepRecord, ...]
    ttfa_ms: float | None
    total_latency_ms: float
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

    run_id = uuid.uuid4().hex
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
            run_id=run_id,
            step_index=0,
            ttfa_ms=None,
            step_latency_ms=elapsed_ms,
            final_status="proposal_failed",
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
        step_latency_ms = (time.perf_counter() - started_at) * 1000.0
        append_action_log(
            proposed_action=proposal,
            approved=False,
            execution_status="blocked_by_policy",
            command_to_proposal_ms=command_to_proposal_ms,
            log_path=log_path,
            run_id=run_id,
            step_index=0,
            ttfa_ms=None,
            step_latency_ms=step_latency_ms,
            final_status="blocked_by_policy",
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
        step_latency_ms = (time.perf_counter() - started_at) * 1000.0
        append_action_log(
            proposed_action=proposal,
            approved=False,
            execution_status="denied",
            command_to_proposal_ms=command_to_proposal_ms,
            log_path=log_path,
            run_id=run_id,
            step_index=0,
            ttfa_ms=None,
            step_latency_ms=step_latency_ms,
            final_status="denied",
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
        step_latency_ms = (time.perf_counter() - started_at) * 1000.0
        append_action_log(
            proposed_action=proposal,
            approved=True,
            execution_status="execution_failed",
            command_to_proposal_ms=command_to_proposal_ms,
            log_path=log_path,
            run_id=run_id,
            step_index=0,
            ttfa_ms=None,
            step_latency_ms=step_latency_ms,
            final_status="execution_failed",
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

    ttfa_ms = (time.perf_counter() - started_at) * 1000.0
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
        run_id=run_id,
        step_index=0,
        ttfa_ms=ttfa_ms,
        step_latency_ms=ttfa_ms,
        final_status="completed",
    )
    return SingleCommandResult(
        proposed_action=proposal,
        approved=True,
        execution_status="executed",
        command_to_proposal_ms=command_to_proposal_ms,
        exit_code=0,
    )


def _summarize_target_for_history(action: str, target: ActionTarget | None) -> str:
    """Create a privacy-redacted target summary for closed-loop step history."""
    if target is None:
        return "none"
    if action == "open_app":
        return f"{target.label} (app_name={target.app_name})"
    if action == "click":
        return f"{target.label} at ({target.x}, {target.y})"
    if action == "type":
        char_len = len(target.text or "")
        if target.x is not None and target.y is not None:
            return f"{target.label} at ({target.x}, {target.y}) (typed {char_len} chars)"
        return f"{target.label} (typed {char_len} chars)"
    if action == "press_key":
        return f"{target.label} (key={target.key})"
    return target.label


def _normalize_to_step_proposal(raw: StepProposal | ProposedAction) -> StepProposal:
    if isinstance(raw, StepProposal):
        return raw
    if isinstance(raw, ProposedAction):
        return StepProposal(
            done=False,
            action=raw.action,
            target=raw.target,
            reasoning=raw.reasoning,
            risk_level=raw.risk_level,
        )
    raise ProposalError(f"Unsupported proposal return type: {type(raw).__name__}")


def _call_propose_fn(
    propose_fn: Callable[..., StepProposal | ProposedAction],
    command: str,
    screenshot: ScreenCapture,
    step_index: int,
    history: Sequence[StepHistoryEntry],
) -> StepProposal:
    """Invoke `propose_fn` supporting both 4-arg loop callables and 2-arg simple callables."""
    sig = inspect.signature(propose_fn)
    params = list(sig.parameters.values())
    accepts_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
    positional_params = [
        p
        for p in params
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]

    if accepts_varargs or len(positional_params) >= 4:
        raw = propose_fn(command, screenshot, step_index, history)
    elif len(positional_params) == 3:
        raw = propose_fn(command, screenshot, step_index)
    else:
        raw = propose_fn(command, screenshot)
    return _normalize_to_step_proposal(raw)


def _abort_for_kill_switch(
    *,
    resolved_run_id: str,
    step_index: int,
    step_started_at: float,
    run_started_at: float,
    proposal: StepProposal | None,
    proposal_latency_ms: float,
    ttfa_ms: float | None,
    step_records: list[StepRecord],
    err: TextIO,
    log_path: Path | str,
    reason: str,
) -> LoopRunResult:
    step_latency_ms = (time.perf_counter() - step_started_at) * 1000.0
    total_latency_ms = (time.perf_counter() - run_started_at) * 1000.0
    append_security_event(
        event_type="kill_switch_triggered",
        reason=reason,
        action=proposal.action if proposal is not None else None,
        target_label=proposal.target.label if (proposal is not None and proposal.target is not None) else None,
        log_path=log_path,
    )
    append_action_log(
        proposed_action=proposal,
        approved=False,
        execution_status="aborted_by_kill_switch",
        command_to_proposal_ms=proposal_latency_ms,
        log_path=log_path,
        run_id=resolved_run_id,
        step_index=step_index,
        ttfa_ms=ttfa_ms,
        step_latency_ms=step_latency_ms,
        final_status="aborted_by_kill_switch",
        error=reason,
    )
    step_records.append(
        StepRecord(
            step_index=step_index,
            proposal=proposal,
            approved=False,
            execution_status="aborted_by_kill_switch",
            screen_changed=None,
            proposal_latency_ms=proposal_latency_ms,
            step_latency_ms=step_latency_ms,
            error=reason,
        )
    )
    err.write(f"ABORTED by global kill switch at step {step_index}: {reason}\n")
    err.flush()
    return LoopRunResult(
        run_id=resolved_run_id,
        final_status="aborted_by_kill_switch",
        steps=tuple(step_records),
        ttfa_ms=ttfa_ms,
        total_latency_ms=total_latency_ms,
        exit_code=130,
        error=reason,
    )


def run_command_loop(
    command: str,
    *,
    max_steps: int = DEFAULT_MAX_STEPS,
    max_unchanged_repeats: int = DEFAULT_MAX_UNCHANGED_REPEATS,
    step_timeout_s: float = DEFAULT_STEP_TIMEOUT_S,
    max_api_retries: int = DEFAULT_MAX_RETRIES,
    retry_backoff_s: float = DEFAULT_BACKOFF_BASE_S,
    verify_delay_s: float = DEFAULT_VERIFY_DELAY_S,
    capture_fn: Callable[[], ScreenCapture] = capture_downscaled_screenshot,
    propose_fn: Callable[..., StepProposal | ProposedAction] | None = None,
    confirm_fn: Callable[..., bool] = request_user_confirmation,
    execute_fn: Callable[..., None] = execute_approved_action,
    verify_fn: Callable[[ScreenCapture, ScreenCapture], bool] = verify_screen_changed,
    sleep_fn: Callable[[float], None] = time.sleep,
    input_fn: Callable[[str], str] = input,
    output_stream: TextIO | None = None,
    error_stream: TextIO | None = None,
    log_path: Path | str = DEFAULT_LOG_PATH,
    run_id: str | None = None,
    kill_switch: KillSwitch | None = None,
    stop_event: threading.Event | None = None,
) -> LoopRunResult:
    """Execute the Stage 2 closed loop: Observe -> Reason -> Approve -> Act -> Verify."""
    if max_steps < 1:
        raise ValueError("max_steps must be at least 1.")
    if max_unchanged_repeats < 1:
        raise ValueError("max_unchanged_repeats must be at least 1.")
    if step_timeout_s <= 0:
        raise ValueError("step_timeout_s must be positive.")
    if max_api_retries < 0:
        raise ValueError("max_api_retries must be non-negative.")

    out = output_stream if output_stream is not None else sys.stdout
    err = error_stream if error_stream is not None else sys.stderr
    resolved_run_id = run_id if run_id else uuid.uuid4().hex

    cleaned = command.strip()
    if not cleaned:
        err.write("Error: Command cannot be empty.\n")
        err.flush()
        return LoopRunResult(
            run_id=resolved_run_id,
            final_status="proposal_failed",
            steps=(),
            ttfa_ms=None,
            total_latency_ms=0.0,
            exit_code=2,
            error="Empty command.",
        )

    if propose_fn is None:
        def _default_propose(
            cmd: str,
            sc: ScreenCapture,
            step_idx: int,
            hist: Sequence[StepHistoryEntry],
        ) -> StepProposal:
            # Outer loop owns retries so attempts are not multiplied.
            return propose_next_action(
                cmd,
                sc,
                step_index=step_idx,
                history=hist,
                timeout_s=step_timeout_s,
                max_retries=0,
            )

        active_propose_fn: Callable[..., StepProposal | ProposedAction] = _default_propose
    else:
        active_propose_fn = propose_fn

    run_started_at = time.perf_counter()
    active_stop_event = stop_event if stop_event is not None else (kill_switch.stop_event if kill_switch is not None else None)

    def _kill_reason() -> str:
        if kill_switch is not None and kill_switch.reason:
            return kill_switch.reason
        return "Global kill switch triggered."

    def _interruptible_sleep(duration_s: float) -> None:
        if duration_s <= 0:
            return
        if active_stop_event is not None and sleep_fn is time.sleep:
            active_stop_event.wait(timeout=duration_s)
        else:
            sleep_fn(duration_s)

    ttfa_ms: float | None = None
    step_records: list[StepRecord] = []
    history: list[StepHistoryEntry] = []
    last_action_sig: tuple[Any, ...] | None = None
    unchanged_repeat_count = 0

    for step_index in range(max_steps):
        step_started_at = time.perf_counter()

        if active_stop_event is not None and active_stop_event.is_set():
            return _abort_for_kill_switch(
                resolved_run_id=resolved_run_id,
                step_index=step_index,
                step_started_at=step_started_at,
                run_started_at=run_started_at,
                proposal=None,
                proposal_latency_ms=0.0,
                ttfa_ms=ttfa_ms,
                step_records=step_records,
                err=err,
                log_path=log_path,
                reason=_kill_reason(),
            )

        # 1. OBSERVE: Capture a fresh screenshot before reasoning.
        try:
            pre_screenshot = capture_fn()
        except (RuntimeError, ValueError, OSError) as exc:
            step_latency_ms = (time.perf_counter() - step_started_at) * 1000.0
            total_latency_ms = (time.perf_counter() - run_started_at) * 1000.0
            error_msg = f"Observation failed: {exc or type(exc).__name__}"
            append_action_log(
                proposed_action=None,
                approved=False,
                execution_status="proposal_failed",
                command_to_proposal_ms=step_latency_ms,
                log_path=log_path,
                run_id=resolved_run_id,
                step_index=step_index,
                ttfa_ms=ttfa_ms,
                step_latency_ms=step_latency_ms,
                final_status="proposal_failed",
                error=error_msg,
            )
            step_records.append(
                StepRecord(
                    step_index=step_index,
                    proposal=None,
                    approved=False,
                    execution_status="proposal_failed",
                    screen_changed=None,
                    proposal_latency_ms=step_latency_ms,
                    step_latency_ms=step_latency_ms,
                    error=error_msg,
                )
            )
            err.write(f"Step {step_index} failed closed: {error_msg}\n")
            err.flush()
            return LoopRunResult(
                run_id=resolved_run_id,
                final_status="proposal_failed",
                steps=tuple(step_records),
                ttfa_ms=ttfa_ms,
                total_latency_ms=total_latency_ms,
                exit_code=1,
                error=error_msg,
            )

        observed_fg_hwnd = (
            get_foreground_window_handle()
            if execute_fn is execute_approved_action
            else None
        )

        # 2. REASON: Request structured next action + `done` state under per-step timeout & retry.
        try:
            history_snapshot = tuple(history)
            proposal = invoke_with_retry_and_timeout(
                lambda sc=pre_screenshot, idx=step_index, hist=history_snapshot: _call_propose_fn(
                    active_propose_fn,
                    cleaned,
                    sc,
                    idx,
                    hist,
                ),
                timeout_s=step_timeout_s,
                max_retries=max_api_retries,
                backoff_base_s=retry_backoff_s,
                sleep_fn=sleep_fn,
            )
        except (ProposalError, RuntimeError, ValueError, OSError) as exc:
            proposal_latency_ms = (time.perf_counter() - step_started_at) * 1000.0
            total_latency_ms = (time.perf_counter() - run_started_at) * 1000.0
            error_msg = str(exc) or type(exc).__name__
            append_action_log(
                proposed_action=None,
                approved=False,
                execution_status="proposal_failed",
                command_to_proposal_ms=proposal_latency_ms,
                log_path=log_path,
                run_id=resolved_run_id,
                step_index=step_index,
                ttfa_ms=ttfa_ms,
                step_latency_ms=proposal_latency_ms,
                final_status="proposal_failed",
                error=error_msg,
            )
            step_records.append(
                StepRecord(
                    step_index=step_index,
                    proposal=None,
                    approved=False,
                    execution_status="proposal_failed",
                    screen_changed=None,
                    proposal_latency_ms=proposal_latency_ms,
                    step_latency_ms=proposal_latency_ms,
                    error=error_msg,
                )
            )
            err.write(f"Action proposal failed closed at step {step_index}: {error_msg}\n")
            err.flush()
            return LoopRunResult(
                run_id=resolved_run_id,
                final_status="proposal_failed",
                steps=tuple(step_records),
                ttfa_ms=ttfa_ms,
                total_latency_ms=total_latency_ms,
                exit_code=1,
                error=error_msg,
            )

        proposal_latency_ms = (time.perf_counter() - step_started_at) * 1000.0

        if active_stop_event is not None and active_stop_event.is_set():
            return _abort_for_kill_switch(
                resolved_run_id=resolved_run_id,
                step_index=step_index,
                step_started_at=step_started_at,
                run_started_at=run_started_at,
                proposal=proposal,
                proposal_latency_ms=proposal_latency_ms,
                ttfa_ms=ttfa_ms,
                step_records=step_records,
                err=err,
                log_path=log_path,
                reason=_kill_reason(),
            )

        # Terminal completion check (`done` state reached).
        if proposal.done:
            step_latency_ms = (time.perf_counter() - step_started_at) * 1000.0
            total_latency_ms = (time.perf_counter() - run_started_at) * 1000.0
            append_action_log(
                proposed_action=proposal,
                approved=False,
                execution_status="done",
                command_to_proposal_ms=proposal_latency_ms,
                log_path=log_path,
                run_id=resolved_run_id,
                step_index=step_index,
                ttfa_ms=ttfa_ms,
                step_latency_ms=step_latency_ms,
                final_status="completed",
            )
            step_records.append(
                StepRecord(
                    step_index=step_index,
                    proposal=proposal,
                    approved=False,
                    execution_status="done",
                    screen_changed=None,
                    proposal_latency_ms=proposal_latency_ms,
                    step_latency_ms=step_latency_ms,
                )
            )
            out.write(
                f"Goal complete at step {step_index} | total latency: {total_latency_ms:.1f} ms\n"
            )
            out.flush()
            return LoopRunResult(
                run_id=resolved_run_id,
                final_status="completed",
                steps=tuple(step_records),
                ttfa_ms=ttfa_ms,
                total_latency_ms=total_latency_ms,
                exit_code=0,
            )

        executable_proposal = proposal.to_proposed_action()

        # 3. POLICY + APPROVE: Enforce local policy gate, then explicit user confirmation gate.
        decision = evaluate_policy(executable_proposal)
        if not decision.allowed:
            out.write(format_proposal_for_terminal(executable_proposal) + "\n")
            out.flush()
            reason = decision.reason or "Blocked by local safety policy."
            err.write(f"{reason}\n")
            err.flush()
            step_latency_ms = (time.perf_counter() - step_started_at) * 1000.0
            total_latency_ms = (time.perf_counter() - run_started_at) * 1000.0
            append_action_log(
                proposed_action=proposal,
                approved=False,
                execution_status="blocked_by_policy",
                command_to_proposal_ms=proposal_latency_ms,
                log_path=log_path,
                run_id=resolved_run_id,
                step_index=step_index,
                ttfa_ms=ttfa_ms,
                step_latency_ms=step_latency_ms,
                final_status="blocked_by_policy",
                error=reason,
            )
            step_records.append(
                StepRecord(
                    step_index=step_index,
                    proposal=proposal,
                    approved=False,
                    execution_status="blocked_by_policy",
                    screen_changed=None,
                    proposal_latency_ms=proposal_latency_ms,
                    step_latency_ms=step_latency_ms,
                    error=reason,
                )
            )
            return LoopRunResult(
                run_id=resolved_run_id,
                final_status="blocked_by_policy",
                steps=tuple(step_records),
                ttfa_ms=ttfa_ms,
                total_latency_ms=total_latency_ms,
                exit_code=1,
                error=reason,
            )

        approved = bool(
            confirm_fn(
                executable_proposal,
                input_fn=input_fn,
                output_stream=out,
            )
        )
        if not approved:
            out.write("Action DENIED. Halting execution loop.\n")
            out.flush()
            step_latency_ms = (time.perf_counter() - step_started_at) * 1000.0
            total_latency_ms = (time.perf_counter() - run_started_at) * 1000.0
            append_action_log(
                proposed_action=proposal,
                approved=False,
                execution_status="denied",
                command_to_proposal_ms=proposal_latency_ms,
                log_path=log_path,
                run_id=resolved_run_id,
                step_index=step_index,
                ttfa_ms=ttfa_ms,
                step_latency_ms=step_latency_ms,
                final_status="denied",
            )
            step_records.append(
                StepRecord(
                    step_index=step_index,
                    proposal=proposal,
                    approved=False,
                    execution_status="denied",
                    screen_changed=None,
                    proposal_latency_ms=proposal_latency_ms,
                    step_latency_ms=step_latency_ms,
                )
            )
            return LoopRunResult(
                run_id=resolved_run_id,
                final_status="denied",
                steps=tuple(step_records),
                ttfa_ms=ttfa_ms,
                total_latency_ms=total_latency_ms,
                exit_code=0,
            )

        if (
            observed_fg_hwnd is not None
            and executable_proposal.action != "open_app"
            and get_foreground_window_handle() != observed_fg_hwnd
            and restore_foreground_window(observed_fg_hwnd)
        ):
            wait_for_focus_change(
                get_foreground_window_handle,
                observed_fg_hwnd,
                timeout_s=0.12,
                poll_interval_s=0.008,
                stop_event=active_stop_event,
            )

        if active_stop_event is not None and active_stop_event.is_set():
            return _abort_for_kill_switch(
                resolved_run_id=resolved_run_id,
                step_index=step_index,
                step_started_at=step_started_at,
                run_started_at=run_started_at,
                proposal=proposal,
                proposal_latency_ms=proposal_latency_ms,
                ttfa_ms=ttfa_ms,
                step_records=step_records,
                err=err,
                log_path=log_path,
                reason=_kill_reason(),
            )

        # 4. ACT: Execute the approved atomic action.
        try:
            if execute_fn is execute_approved_action:
                execute_fn(
                    executable_proposal,
                    token=ApprovedExecutionToken(approved=True),
                    screenshot=pre_screenshot,
                    stop_event=active_stop_event,
                    security_log_path=log_path,
                )
            else:
                execute_fn(
                    executable_proposal,
                    token=ApprovedExecutionToken(approved=True),
                    screenshot=pre_screenshot,
                )
        except KillSwitchTriggeredError as exc:
            return _abort_for_kill_switch(
                resolved_run_id=resolved_run_id,
                step_index=step_index,
                step_started_at=step_started_at,
                run_started_at=run_started_at,
                proposal=proposal,
                proposal_latency_ms=proposal_latency_ms,
                ttfa_ms=ttfa_ms,
                step_records=step_records,
                err=err,
                log_path=log_path,
                reason=str(exc) or _kill_reason(),
            )
        except PasswordFieldBlockedError as exc:
            error_msg = str(exc) or "Hard-blocked: focused UI element is a password or secret field."
            err.write(f"Security block at step {step_index}: {error_msg}\n")
            err.flush()
            step_latency_ms = (time.perf_counter() - step_started_at) * 1000.0
            total_latency_ms = (time.perf_counter() - run_started_at) * 1000.0
            append_action_log(
                proposed_action=proposal,
                approved=True,
                execution_status="blocked_by_policy",
                command_to_proposal_ms=proposal_latency_ms,
                log_path=log_path,
                run_id=resolved_run_id,
                step_index=step_index,
                ttfa_ms=ttfa_ms,
                step_latency_ms=step_latency_ms,
                final_status="blocked_by_policy",
                error=error_msg,
            )
            step_records.append(
                StepRecord(
                    step_index=step_index,
                    proposal=proposal,
                    approved=True,
                    execution_status="blocked_by_policy",
                    screen_changed=None,
                    proposal_latency_ms=proposal_latency_ms,
                    step_latency_ms=step_latency_ms,
                    error=error_msg,
                )
            )
            return LoopRunResult(
                run_id=resolved_run_id,
                final_status="blocked_by_policy",
                steps=tuple(step_records),
                ttfa_ms=ttfa_ms,
                total_latency_ms=total_latency_ms,
                exit_code=1,
                error=error_msg,
            )
        except (ExecutionError, PermissionError, RuntimeError, ValueError, OSError) as exc:
            error_msg = str(exc) or type(exc).__name__
            err.write(f"Execution failed at step {step_index}: {error_msg}\n")
            err.flush()
            step_latency_ms = (time.perf_counter() - step_started_at) * 1000.0
            total_latency_ms = (time.perf_counter() - run_started_at) * 1000.0
            append_action_log(
                proposed_action=proposal,
                approved=True,
                execution_status="execution_failed",
                command_to_proposal_ms=proposal_latency_ms,
                log_path=log_path,
                run_id=resolved_run_id,
                step_index=step_index,
                ttfa_ms=ttfa_ms,
                step_latency_ms=step_latency_ms,
                final_status="execution_failed",
                error=error_msg,
            )
            step_records.append(
                StepRecord(
                    step_index=step_index,
                    proposal=proposal,
                    approved=True,
                    execution_status="execution_failed",
                    screen_changed=None,
                    proposal_latency_ms=proposal_latency_ms,
                    step_latency_ms=step_latency_ms,
                    error=error_msg,
                )
            )
            return LoopRunResult(
                run_id=resolved_run_id,
                final_status="execution_failed",
                steps=tuple(step_records),
                ttfa_ms=ttfa_ms,
                total_latency_ms=total_latency_ms,
                exit_code=1,
                error=error_msg,
            )

        if ttfa_ms is None:
            ttfa_ms = (time.perf_counter() - run_started_at) * 1000.0

        # 5. VERIFY: Re-observe screen state to detect state change and catch stuck loops.
        if verify_delay_s > 0:
            _interruptible_sleep(verify_delay_s)

        if active_stop_event is not None and active_stop_event.is_set():
            return _abort_for_kill_switch(
                resolved_run_id=resolved_run_id,
                step_index=step_index,
                step_started_at=step_started_at,
                run_started_at=run_started_at,
                proposal=proposal,
                proposal_latency_ms=proposal_latency_ms,
                ttfa_ms=ttfa_ms,
                step_records=step_records,
                err=err,
                log_path=log_path,
                reason=_kill_reason(),
            )

        try:
            post_screenshot = capture_fn()
            screen_changed = bool(verify_fn(pre_screenshot, post_screenshot))
        except (RuntimeError, ValueError, OSError) as exc:
            error_msg = f"Post-action verification capture failed: {exc or type(exc).__name__}"
            err.write(f"Verification failed at step {step_index}: {error_msg}\n")
            err.flush()
            step_latency_ms = (time.perf_counter() - step_started_at) * 1000.0
            total_latency_ms = (time.perf_counter() - run_started_at) * 1000.0
            append_action_log(
                proposed_action=proposal,
                approved=True,
                execution_status="execution_failed",
                command_to_proposal_ms=proposal_latency_ms,
                log_path=log_path,
                run_id=resolved_run_id,
                step_index=step_index,
                ttfa_ms=ttfa_ms,
                step_latency_ms=step_latency_ms,
                final_status="execution_failed",
                error=error_msg,
            )
            step_records.append(
                StepRecord(
                    step_index=step_index,
                    proposal=proposal,
                    approved=True,
                    execution_status="execution_failed",
                    screen_changed=None,
                    proposal_latency_ms=proposal_latency_ms,
                    step_latency_ms=step_latency_ms,
                    error=error_msg,
                )
            )
            return LoopRunResult(
                run_id=resolved_run_id,
                final_status="execution_failed",
                steps=tuple(step_records),
                ttfa_ms=ttfa_ms,
                total_latency_ms=total_latency_ms,
                exit_code=1,
                error=error_msg,
            )

        action_sig = proposal.action_signature()
        if not screen_changed:
            if action_sig == last_action_sig:
                unchanged_repeat_count += 1
            else:
                last_action_sig = action_sig
                unchanged_repeat_count = 1
        else:
            last_action_sig = action_sig
            unchanged_repeat_count = 0

        step_latency_ms = (time.perf_counter() - step_started_at) * 1000.0

        # Guardrail: Stuck / repeat-action detector.
        if unchanged_repeat_count >= max_unchanged_repeats:
            stuck_msg = (
                f"Stuck loop detected: action '{proposal.action}' repeated "
                f"{unchanged_repeat_count} times without screen change."
            )
            err.write(f"{stuck_msg}\n")
            err.flush()
            total_latency_ms = (time.perf_counter() - run_started_at) * 1000.0
            append_action_log(
                proposed_action=proposal,
                approved=True,
                execution_status="stuck_loop_detected",
                command_to_proposal_ms=proposal_latency_ms,
                log_path=log_path,
                run_id=resolved_run_id,
                step_index=step_index,
                ttfa_ms=ttfa_ms,
                step_latency_ms=step_latency_ms,
                final_status="stuck_loop_detected",
                screen_changed=False,
                error=stuck_msg,
            )
            step_records.append(
                StepRecord(
                    step_index=step_index,
                    proposal=proposal,
                    approved=True,
                    execution_status="stuck_loop_detected",
                    screen_changed=False,
                    proposal_latency_ms=proposal_latency_ms,
                    step_latency_ms=step_latency_ms,
                    error=stuck_msg,
                )
            )
            return LoopRunResult(
                run_id=resolved_run_id,
                final_status="stuck_loop_detected",
                steps=tuple(step_records),
                ttfa_ms=ttfa_ms,
                total_latency_ms=total_latency_ms,
                exit_code=1,
                error=stuck_msg,
            )

        is_final_allowed_step = step_index == max_steps - 1
        out.write(
            f"Step {step_index} executed ({proposal.action}) | "
            f"screen_changed={screen_changed} | step latency: {step_latency_ms:.1f} ms\n"
        )
        out.flush()

        # Guardrail: Hard `max_steps` cap reached without reaching `done`.
        if is_final_allowed_step:
            cap_msg = f"Hard max_steps limit ({max_steps}) reached before goal completion."
            err.write(f"{cap_msg}\n")
            err.flush()
            total_latency_ms = (time.perf_counter() - run_started_at) * 1000.0
            append_action_log(
                proposed_action=proposal,
                approved=True,
                execution_status="max_steps_exceeded",
                command_to_proposal_ms=proposal_latency_ms,
                log_path=log_path,
                run_id=resolved_run_id,
                step_index=step_index,
                ttfa_ms=ttfa_ms,
                step_latency_ms=step_latency_ms,
                final_status="max_steps_exceeded",
                screen_changed=screen_changed,
                error=cap_msg,
            )
            step_records.append(
                StepRecord(
                    step_index=step_index,
                    proposal=proposal,
                    approved=True,
                    execution_status="max_steps_exceeded",
                    screen_changed=screen_changed,
                    proposal_latency_ms=proposal_latency_ms,
                    step_latency_ms=step_latency_ms,
                    error=cap_msg,
                )
            )
            return LoopRunResult(
                run_id=resolved_run_id,
                final_status="max_steps_exceeded",
                steps=tuple(step_records),
                ttfa_ms=ttfa_ms,
                total_latency_ms=total_latency_ms,
                exit_code=1,
                error=cap_msg,
            )

        append_action_log(
            proposed_action=proposal,
            approved=True,
            execution_status="executed",
            command_to_proposal_ms=proposal_latency_ms,
            log_path=log_path,
            run_id=resolved_run_id,
            step_index=step_index,
            ttfa_ms=ttfa_ms,
            step_latency_ms=step_latency_ms,
            final_status=None,
            screen_changed=screen_changed,
        )
        step_records.append(
            StepRecord(
                step_index=step_index,
                proposal=proposal,
                approved=True,
                execution_status="executed",
                screen_changed=screen_changed,
                proposal_latency_ms=proposal_latency_ms,
                step_latency_ms=step_latency_ms,
            )
        )
        history.append(
            StepHistoryEntry(
                step_index=step_index,
                action=proposal.action,
                target_summary=_summarize_target_for_history(proposal.action, proposal.target),
                execution_status="executed",
                screen_changed=screen_changed,
            )
        )

    # Unreachable because `step_index == max_steps - 1` returns above, kept for type exhaustiveness.
    total_latency_ms = (time.perf_counter() - run_started_at) * 1000.0
    return LoopRunResult(
        run_id=resolved_run_id,
        final_status="max_steps_exceeded",
        steps=tuple(step_records),
        ttfa_ms=ttfa_ms,
        total_latency_ms=total_latency_ms,
        exit_code=1,
        error=f"Hard max_steps limit ({max_steps}) reached.",
    )
