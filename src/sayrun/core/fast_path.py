"""Deterministic local fast-path router for low-risk desktop commands (Stage 5).

Handles simple allowlisted commands (`open notepad`, `open notepad and type <text>`,
`scroll down/up`, and `type <text>` when a non-password target is focused) locally
without a Gemini round-trip.

SECURITY INVARIANTS (non-bypassable):
- Every generated `ProposedAction` is validated through Stage 3 `evaluate_policy()`.
- Any command involving destructive keywords, shells, unknown apps, or credentials
  refuses fast-path execution and returns `None` (falling back to the gated model path).
- `type <text>` checks `IsPassword` / credential indicators via `check_focused_element_for_password`
  when a focus inspector is provided, hard-blocking password fields via `PasswordFieldBlockedError`.
"""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from sayrun.adapters.executor import ApprovedExecutionToken, execute_approved_action
from sayrun.core.schemas import ActionTarget, ProposedAction
from sayrun.observability.action_logger import (
    DEFAULT_LOG_PATH,
    append_action_log,
    append_security_event,
)
from sayrun.safety.kill_switch import KillSwitchTriggeredError
from sayrun.safety.password_guard import (
    FocusedElementInfo,
    PasswordFieldBlockedError,
    check_focused_element_for_password,
    get_focused_uia_element,
)
from sayrun.safety.policy import evaluate_policy

_OPEN_NOTEPAD_RE = re.compile(
    r"^(?:please\s+)?(?:open|launch|start)\s+notepad(?:\.exe)?[.!]*$",
    re.IGNORECASE,
)
_OPEN_NOTEPAD_AND_TYPE_RE = re.compile(
    r"^(?:please\s+)?(?:open|launch|start)\s+notepad(?:\.exe)?\s+(?:and|then|,)\s+type\s+(.+)$",
    re.IGNORECASE | re.DOTALL,
)
_SCROLL_RE = re.compile(
    r"^(?:please\s+)?scroll\s+(down|up)[.!]*$",
    re.IGNORECASE,
)
_TYPE_TEXT_RE = re.compile(
    r"^(?:please\s+)?type\s+(.+)$",
    re.IGNORECASE | re.DOTALL,
)


@dataclass(frozen=True, slots=True)
class FastPathPlan:
    """Validated local execution plan produced without a Gemini round-trip."""

    command: str
    steps: tuple[ProposedAction, ...]
    matched_rule: str
    requires_focus_check: bool = False


@dataclass(frozen=True, slots=True)
class FastPathExecutionResult:
    """Outcome and timing metrics for a locally executed fast-path plan."""

    matched_rule: str
    executed_steps: int
    ttfa_ms: float | None
    tpa_ms: float | None
    total_latency_ms: float
    step_latencies_ms: tuple[float, ...]
    status: str
    error: str | None = None


def _strip_matching_quotes(text: str) -> str:
    cleaned = text.strip()
    if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in ("'", '"'):
        return cleaned[1:-1]
    return cleaned


def _validate_plan_against_policy(steps: tuple[ProposedAction, ...]) -> bool:
    """Return True only when every step is strictly allowed with no confirmation wall override."""
    for step in steps:
        decision = evaluate_policy(step)
        if not decision.allowed or decision.requires_confirmation:
            return False
    return True


def route_local_fast_path(
    command: str,
    *,
    focused_element_fn: Callable[[], FocusedElementInfo | None] | None = None,
) -> FastPathPlan | None:
    """Attempt to match `command` to a deterministic, low-risk local action plan.

    Returns `None` when the command does not match a safe fast-path rule or when policy
    requires confirmation/blocking (so the caller falls back to the normal gated path).
    Raises `PasswordFieldBlockedError` when `type <text>` is attempted while a password
    or credential element is currently focused.
    """
    if not command or not command.strip():
        return None
    cleaned = command.strip()

    # 1. "open notepad and type <text>"
    m_open_type = _OPEN_NOTEPAD_AND_TYPE_RE.match(cleaned)
    if m_open_type:
        text = _strip_matching_quotes(m_open_type.group(1))
        if not text:
            return None
        steps = (
            ProposedAction(
                action="open_app",
                target=ActionTarget(label="Notepad", app_name="notepad.exe"),
                reasoning="Local fast-path: launch allowlisted Notepad.",
                risk_level="low",
            ),
            ProposedAction(
                action="type",
                target=ActionTarget(label="Notepad editor", text=text),
                reasoning="Local fast-path: type requested text into Notepad editor.",
                risk_level="low",
            ),
        )
        if not _validate_plan_against_policy(steps):
            return None
        return FastPathPlan(
            command=cleaned,
            steps=steps,
            matched_rule="open_notepad_and_type",
            requires_focus_check=True,
        )

    # 2. "open notepad"
    if _OPEN_NOTEPAD_RE.match(cleaned):
        steps = (
            ProposedAction(
                action="open_app",
                target=ActionTarget(label="Notepad", app_name="notepad.exe"),
                reasoning="Local fast-path: launch allowlisted Notepad.",
                risk_level="low",
            ),
        )
        if not _validate_plan_against_policy(steps):
            return None
        return FastPathPlan(
            command=cleaned,
            steps=steps,
            matched_rule="open_notepad",
            requires_focus_check=False,
        )

    # 3. "scroll down" / "scroll up"
    m_scroll = _SCROLL_RE.match(cleaned)
    if m_scroll:
        direction = m_scroll.group(1).lower()
        key = "page_down" if direction == "down" else "page_up"
        steps = (
            ProposedAction(
                action="press_key",
                target=ActionTarget(label=f"Scroll {direction}", key=key),
                reasoning=f"Local fast-path: scroll {direction} using {key}.",
                risk_level="low",
            ),
        )
        if not _validate_plan_against_policy(steps):
            return None
        return FastPathPlan(
            command=cleaned,
            steps=steps,
            matched_rule=f"scroll_{direction}",
            requires_focus_check=False,
        )

    # 4. "type <text>" (only when target is already focused & NOT a password/credential field)
    m_type = _TYPE_TEXT_RE.match(cleaned)
    if m_type:
        text = _strip_matching_quotes(m_type.group(1))
        if not text:
            return None
        if focused_element_fn is not None:
            pw_check = check_focused_element_for_password(focus_inspector_fn=focused_element_fn)
            if pw_check.blocked:
                raise PasswordFieldBlockedError(
                    pw_check.reason
                    or "Hard-blocked: focused UI element is a password or secret field."
                )
        steps = (
            ProposedAction(
                action="type",
                target=ActionTarget(label="Focused input", text=text),
                reasoning="Local fast-path: type requested text into focused element.",
                risk_level="low",
            ),
        )
        if not _validate_plan_against_policy(steps):
            return None
        return FastPathPlan(
            command=cleaned,
            steps=steps,
            matched_rule="type_focused",
            requires_focus_check=True,
        )

    return None


def execute_fast_path(
    plan: FastPathPlan,
    *,
    token: ApprovedExecutionToken,
    confirm_fn: Callable[[ProposedAction], bool] | None = None,
    execute_fn: Callable[..., None] = execute_approved_action,
    focus_inspector_fn: Callable[[], FocusedElementInfo | None] | None = None,
    stop_event: threading.Event | None = None,
    log_path: Path | str = DEFAULT_LOG_PATH,
    run_id: str | None = None,
) -> FastPathExecutionResult:
    """Execute a validated `FastPathPlan` through the Stage 3 policy, kill-switch, and password gates."""
    run_started = time.perf_counter()
    ttfa_ms: float | None = None
    step_latencies: list[float] = []
    executed_steps = 0

    inspector = (
        focus_inspector_fn
        if focus_inspector_fn is not None
        else (get_focused_uia_element if execute_fn is execute_approved_action else None)
    )

    for idx, action in enumerate(plan.steps):
        step_started = time.perf_counter()

        if stop_event is not None and stop_event.is_set():
            total_ms = (time.perf_counter() - run_started) * 1000.0
            append_security_event(
                event_type="kill_switch_triggered",
                reason="Fast-path aborted by global kill switch.",
                action=action.action,
                target_label=action.target.label,
                log_path=log_path,
            )
            return FastPathExecutionResult(
                matched_rule=plan.matched_rule,
                executed_steps=executed_steps,
                ttfa_ms=ttfa_ms,
                tpa_ms=(sum(step_latencies) / len(step_latencies)) if step_latencies else None,
                total_latency_ms=total_ms,
                step_latencies_ms=tuple(step_latencies),
                status="aborted_by_kill_switch",
                error="Global kill switch active.",
            )

        decision = evaluate_policy(action)
        if not decision.allowed:
            total_ms = (time.perf_counter() - run_started) * 1000.0
            return FastPathExecutionResult(
                matched_rule=plan.matched_rule,
                executed_steps=executed_steps,
                ttfa_ms=ttfa_ms,
                tpa_ms=(sum(step_latencies) / len(step_latencies)) if step_latencies else None,
                total_latency_ms=total_ms,
                step_latencies_ms=tuple(step_latencies),
                status="blocked_by_policy",
                error=decision.reason or "Blocked by local safety policy.",
            )

        if confirm_fn is not None and not bool(confirm_fn(action)):
            total_ms = (time.perf_counter() - run_started) * 1000.0
            return FastPathExecutionResult(
                matched_rule=plan.matched_rule,
                executed_steps=executed_steps,
                ttfa_ms=ttfa_ms,
                tpa_ms=(sum(step_latencies) / len(step_latencies)) if step_latencies else None,
                total_latency_ms=total_ms,
                step_latencies_ms=tuple(step_latencies),
                status="denied",
                error="Denied by confirmation wall.",
            )

        try:
            if execute_fn is execute_approved_action:
                execute_fn(
                    action,
                    token=token,
                    stop_event=stop_event,
                    focus_inspector_fn=inspector,
                    security_log_path=log_path,
                )
            else:
                if action.action == "type" and inspector is not None:
                    pw_check = check_focused_element_for_password(focus_inspector_fn=inspector)
                    if pw_check.blocked:
                        raise PasswordFieldBlockedError(
                            pw_check.reason
                            or "Hard-blocked: focused UI element is a password or secret field."
                        )
                execute_fn(action, token=token)
        except KillSwitchTriggeredError as exc:
            total_ms = (time.perf_counter() - run_started) * 1000.0
            return FastPathExecutionResult(
                matched_rule=plan.matched_rule,
                executed_steps=executed_steps,
                ttfa_ms=ttfa_ms,
                tpa_ms=(sum(step_latencies) / len(step_latencies)) if step_latencies else None,
                total_latency_ms=total_ms,
                step_latencies_ms=tuple(step_latencies),
                status="aborted_by_kill_switch",
                error=str(exc),
            )
        except PasswordFieldBlockedError as exc:
            total_ms = (time.perf_counter() - run_started) * 1000.0
            append_security_event(
                event_type="password_field_blocked",
                reason=str(exc),
                action=action.action,
                target_label=action.target.label,
                log_path=log_path,
            )
            return FastPathExecutionResult(
                matched_rule=plan.matched_rule,
                executed_steps=executed_steps,
                ttfa_ms=ttfa_ms,
                tpa_ms=(sum(step_latencies) / len(step_latencies)) if step_latencies else None,
                total_latency_ms=total_ms,
                step_latencies_ms=tuple(step_latencies),
                status="blocked_by_policy",
                error=str(exc),
            )

        step_ms = (time.perf_counter() - step_started) * 1000.0
        step_latencies.append(step_ms)
        if ttfa_ms is None:
            ttfa_ms = (time.perf_counter() - run_started) * 1000.0
        executed_steps += 1

        append_action_log(
            proposed_action=action,
            approved=True,
            execution_status="executed",
            command_to_proposal_ms=0.0,
            log_path=log_path,
            run_id=run_id,
            step_index=idx,
            ttfa_ms=ttfa_ms,
            step_latency_ms=step_ms,
            final_status="completed" if idx == len(plan.steps) - 1 else None,
        )

    total_ms = (time.perf_counter() - run_started) * 1000.0
    return FastPathExecutionResult(
        matched_rule=plan.matched_rule,
        executed_steps=executed_steps,
        ttfa_ms=ttfa_ms,
        tpa_ms=(sum(step_latencies) / len(step_latencies)) if step_latencies else None,
        total_latency_ms=total_ms,
        step_latencies_ms=tuple(step_latencies),
        status="completed",
    )
