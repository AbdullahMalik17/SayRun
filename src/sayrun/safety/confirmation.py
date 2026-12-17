"""Local policy validation and explicit terminal confirmation wall for Stage 1."""

from __future__ import annotations

import re
import sys
from collections.abc import Callable
from dataclasses import dataclass
from typing import TextIO

from sayrun.core.schemas import ProposedAction

# Explicit safe allowlist for open_app starting with notepad.exe (lowercase normalized).
SAFE_APP_ALLOWLIST: dict[str, str] = {
    "notepad": "notepad.exe",
    "notepad.exe": "notepad.exe",
}

_CREDENTIAL_PATTERNS = re.compile(
    r"\b(password|passwd|passcode|pin|secret|api[_\s-]*key|token|credential|cvv|ssn)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class PolicyDecision:
    """Outcome of local non-bypassable policy inspection."""

    allowed: bool
    reason: str | None = None
    normalized_app: str | None = None


def evaluate_policy(proposal: ProposedAction) -> PolicyDecision:
    """Enforce local password-field blocking and open_app executable allowlist."""
    # Never interact with credential or secret targets.
    if _CREDENTIAL_PATTERNS.search(proposal.target.label):
        return PolicyDecision(
            allowed=False,
            reason="Blocked by safety policy: credential or password field detected in target.",
        )

    if proposal.action == "open_app":
        raw_app = (proposal.target.app_name or "").strip().lower()
        normalized = SAFE_APP_ALLOWLIST.get(raw_app)
        if normalized is None:
            allowed_list = ", ".join(sorted(set(SAFE_APP_ALLOWLIST.values())))
            return PolicyDecision(
                allowed=False,
                reason=(
                    f"Blocked by safety policy: '{proposal.target.app_name}' is not in the "
                    f"approved Stage 1 app allowlist ({allowed_list})."
                ),
            )
        return PolicyDecision(allowed=True, normalized_app=normalized)

    return PolicyDecision(allowed=True)


def format_proposal_for_terminal(proposal: ProposedAction) -> str:
    """Render a clear, human-readable summary of the proposed action before confirmation."""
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
    lines.append(f"  Risk Level : {proposal.risk_level.upper()}")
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
