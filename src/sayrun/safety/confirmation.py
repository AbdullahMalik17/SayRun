"""Local policy validation and explicit terminal confirmation wall."""

from __future__ import annotations

import sys
from collections.abc import Callable
from typing import TextIO

from sayrun.core.schemas import ProposedAction
from sayrun.safety.policy import (
    SAFE_APP_ALLOWLIST,
    PolicyDecision,
    classify_action,
    evaluate_policy,
)

__all__ = [
    "SAFE_APP_ALLOWLIST",
    "PolicyDecision",
    "evaluate_policy",
    "format_proposal_for_terminal",
    "request_user_confirmation",
]


def format_proposal_for_terminal(proposal: ProposedAction) -> str:
    """Render a clear, human-readable summary of the proposed action before confirmation."""
    classification = classify_action(proposal)
    effective_risk = classification.effective_risk.upper()
    llm_risk = proposal.risk_level.upper()

    lines = [
        "=== SayRun Proposed Action ===",
        f"  Action     : {proposal.action}",
        f"  Target     : {proposal.target.label}",
    ]
    if proposal.action == "open_app" and proposal.target.app_name:
        lines.append(f"  Executable : {proposal.target.app_name}")
    if proposal.target.x is not None and proposal.target.y is not None:
        lines.append(f"  Coords (px): ({proposal.target.x}, {proposal.target.y})")
    if proposal.action == "type" and proposal.target.text is not None:
        lines.append(f"  Text       : {proposal.target.text!r} ({len(proposal.target.text)} chars)")
    if proposal.action == "press_key" and proposal.target.key is not None:
        lines.append(f"  Key        : {proposal.target.key}")
    if effective_risk != llm_risk:
        lines.append(f"  Risk Level : {effective_risk} (policy override; model reported {llm_risk})")
    else:
        lines.append(f"  Risk Level : {effective_risk}")
    if classification.requires_confirmation and classification.reasons:
        lines.append(f"  Policy Wall: {' | '.join(classification.reasons)}")
    lines.append(f"  Reasoning  : {proposal.reasoning}")
    lines.append("==============================")
    return "\n".join(lines)


def request_user_confirmation(
    proposal: ProposedAction,
    *,
    input_fn: Callable[[str], str] = input,
    output_stream: TextIO | None = None,
) -> bool:
    """Display the proposed action and require explicit 'y' confirmation.

    Defaults to DENY (False) on 'n', empty input, any other string, EOFError, or KeyboardInterrupt.
    """
    stream = output_stream if output_stream is not None else sys.stdout
    stream.write(format_proposal_for_terminal(proposal) + "\n")
    stream.flush()

    try:
        answer = input_fn("Approve and execute this single action? [y/N]: ")
    except (EOFError, KeyboardInterrupt):
        stream.write("\nConfirmation interrupted or closed. Defaulting to DENY.\n")
        stream.flush()
        return False

    if not isinstance(answer, str):
        return False

    # Strict explicit 'y' confirmation only (case-insensitive single 'y').
    return answer.strip().lower() == "y"
