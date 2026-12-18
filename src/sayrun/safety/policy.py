"""Deterministic local policy classifier and confirmation-wall rules.

Classifies every proposed action independently of the LLM's self-reported `risk_level`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from sayrun.core.schemas import ProposedAction, RiskLevel

# Explicit safe allowlist for open_app starting with notepad.exe (lowercase normalized).
SAFE_APP_ALLOWLIST: dict[str, str] = {
    "notepad": "notepad.exe",
    "notepad.exe": "notepad.exe",
}

DESTRUCTIVE_LABEL_KEYWORDS: tuple[str, ...] = (
    "send",
    "delete",
    "remove",
    "pay",
    "buy",
    "checkout",
    "submit",
    "transfer",
    "confirm",
    "publish",
)

SHELL_EXECUTABLES: frozenset[str] = frozenset(
    {
        "cmd",
        "cmd.exe",
        "powershell",
        "powershell.exe",
        "pwsh",
        "pwsh.exe",
        "wt",
        "wt.exe",
        "bash",
        "bash.exe",
        "sh",
        "sh.exe",
        "wsl",
        "wsl.exe",
    }
)

FILE_DELETION_SHORTCUTS: frozenset[str] = frozenset(
    {
        "delete",
        "del",
        "shift+delete",
        "shift+del",
        "ctrl+d",
    }
)

_DESTRUCTIVE_LABEL_PATTERN = re.compile(
    r"\b(" + "|".join(re.escape(kw) for kw in DESTRUCTIVE_LABEL_KEYWORDS) + r")\b",
    re.IGNORECASE,
)

_CREDENTIAL_PATTERNS = re.compile(
    r"\b(password|passwd|passcode|pin|otp|one[\s_-]*time(?:[\s_-]*(?:code|password|pin))?"
    r"|2fa|mfa|totp|secret|api[_\s-]*key|token|credential|cvv|ssn)\b",
    re.IGNORECASE,
)

_SHELL_TEXT_PATTERN = re.compile(
    r"\b(cmd\.exe|powershell\.exe|wt\.exe|pwsh\.exe)\b",
    re.IGNORECASE,
)

PolicyVerdict = Literal["allow", "require_confirmation", "block"]


@dataclass(frozen=True, slots=True)
class PolicyClassification:
    """Deterministic classification produced independently of LLM risk estimates."""

    verdict: PolicyVerdict
    effective_risk: RiskLevel
    requires_confirmation: bool
    reasons: tuple[str, ...] = ()
    matched_rules: tuple[str, ...] = ()
    normalized_app: str | None = None

    @property
    def blocked(self) -> bool:
        """Return True when the action is hard-blocked regardless of user confirmation."""
        return self.verdict == "block"


@dataclass(frozen=True, slots=True)
class PolicyDecision:
    """Outcome of local non-bypassable policy inspection."""

    allowed: bool
    reason: str | None = None
    normalized_app: str | None = None
    requires_confirmation: bool = False
    effective_risk: RiskLevel = "low"
    matched_rules: tuple[str, ...] = ()


def _normalize_key_chord(raw_key: str) -> str:
    tokens = [part.strip().lower() for part in raw_key.split("+") if part.strip()]
    aliases = {"control": "ctrl", "del": "delete", "return": "enter"}
    normalized = [aliases.get(t, t) for t in tokens]
    return "+".join(normalized)


def _normalize_executable(raw_app: str) -> str:
    cleaned = raw_app.strip().lower()
    # Handle full paths such as C:\Windows\System32\cmd.exe
    if "\\" in cleaned or "/" in cleaned:
        cleaned = re.split(r"[\\/]", cleaned)[-1]
    return cleaned


_CAMEL_BOUNDARY_RE = re.compile(r"([a-z0-9])([A-Z])")


def is_credential_indicator(text: str | None) -> bool:
    """Return True if `text` indicates a password, PIN, OTP, or secret field.

    Splits camelCase and underscore/punctuation delimiters so AutomationIds like
    `txtPassword`, `user_secret_token`, and `inputOTP` are caught without matching
    unrelated substrings such as `opinion` or `spinner`.
    """
    if not text:
        return False
    normalized = _CAMEL_BOUNDARY_RE.sub(r"\1 \2", text)
    normalized = normalized.replace("_", " ").replace("-", " ")
    return bool(_CREDENTIAL_PATTERNS.search(normalized))


def is_shell_executable(app_name: str | None) -> bool:
    """Return True if `app_name` refers to a shell or terminal executable."""
    if not app_name:
        return False
    return _normalize_executable(app_name) in SHELL_EXECUTABLES


def is_destructive_label(label: str | None) -> str | None:
    """Return the matched destructive keyword if `label` contains one, else None."""
    if not label:
        return None
    match = _DESTRUCTIVE_LABEL_PATTERN.search(label)
    return match.group(1).lower() if match else None


def is_file_deletion_shortcut(key: str | None) -> bool:
    """Return True if `key` is a known file deletion keyboard shortcut."""
    if not key:
        return False
    normalized = _normalize_key_chord(key)
    return normalized in {
        _normalize_key_chord(shortcut) for shortcut in FILE_DELETION_SHORTCUTS
    }


def classify_action(proposal: ProposedAction) -> PolicyClassification:
    """Deterministically classify `proposal` independently of `proposal.risk_level`.

    Guarantees:
    - Credential/password/PIN/OTP/secret targets are always hard-blocked (`verdict='block'`).
    - Any label containing a destructive keyword (`send`, `delete`, `remove`, `pay`, `buy`,
      `checkout`, `submit`, `transfer`, `confirm`, `publish`) always sets
      `requires_confirmation=True` and `effective_risk='high'`.
    - Any shell/terminal app (`cmd.exe`, `powershell.exe`, `wt.exe`, etc.) always sets
      `requires_confirmation=True` and `effective_risk='high'`.
    - Any file deletion shortcut always sets `requires_confirmation=True` and
      `effective_risk='high'`.
    """
    reasons: list[str] = []
    matched_rules: list[str] = []
    normalized_app: str | None = None

    # Hard block: never interact with password, PIN, OTP, or secret targets.
    if is_credential_indicator(proposal.target.label):
        return PolicyClassification(
            verdict="block",
            effective_risk="high",
            requires_confirmation=True,
            reasons=("Blocked by safety policy: credential or password field detected in target.",),
            matched_rules=("credential_target",),
        )

    # 1. Destructive label check (independent of LLM's self-reported risk_level).
    destructive_kw = is_destructive_label(proposal.target.label)
    if destructive_kw is not None:
        matched_rules.append(f"destructive_label:{destructive_kw}")
        reasons.append(
            f"Confirmation wall required: target label contains destructive keyword '{destructive_kw}'."
        )

    # 2. Shell / terminal executable check.
    if proposal.action == "open_app":
        raw_app = (proposal.target.app_name or "").strip().lower()
        exe_name = _normalize_executable(raw_app)
        if exe_name in SHELL_EXECUTABLES:
            matched_rules.append(f"shell_app:{exe_name}")
            reasons.append(
                f"Confirmation wall required: shell/terminal application '{proposal.target.app_name}'."
            )
        normalized_app = SAFE_APP_ALLOWLIST.get(exe_name)
    elif _SHELL_TEXT_PATTERN.search(proposal.target.label):
        matched_rules.append("shell_target_label")
        reasons.append(
            "Confirmation wall required: target references a shell/terminal executable."
        )

    # 3. File deletion shortcut check.
    if proposal.action == "press_key" and is_file_deletion_shortcut(proposal.target.key):
        matched_rules.append(f"deletion_shortcut:{_normalize_key_chord(proposal.target.key or '')}")
        reasons.append(
            f"Confirmation wall required: file deletion shortcut '{proposal.target.key}'."
        )

    if matched_rules:
        return PolicyClassification(
            verdict="require_confirmation",
            effective_risk="high",
            requires_confirmation=True,
            reasons=tuple(reasons),
            matched_rules=tuple(matched_rules),
            normalized_app=normalized_app,
        )

    # Non-destructive action: preserve conservative baseline risk (never downgrade below LLM).
    return PolicyClassification(
        verdict="allow",
        effective_risk=proposal.risk_level,
        requires_confirmation=False,
        reasons=(),
        matched_rules=(),
        normalized_app=normalized_app,
    )


def evaluate_policy(proposal: ProposedAction) -> PolicyDecision:
    """Enforce local password-field blocking, destructive flags, and open_app allowlist."""
    classification = classify_action(proposal)
    if classification.blocked:
        return PolicyDecision(
            allowed=False,
            reason=classification.reasons[0]
            if classification.reasons
            else "Blocked by local safety policy.",
            requires_confirmation=True,
            effective_risk="high",
            matched_rules=classification.matched_rules,
        )

    if proposal.action == "open_app":
        raw_app = (proposal.target.app_name or "").strip().lower()
        normalized = SAFE_APP_ALLOWLIST.get(_normalize_executable(raw_app))
        if normalized is None:
            allowed_list = ", ".join(sorted(set(SAFE_APP_ALLOWLIST.values())))
            extra = f" {classification.reasons[0]}" if classification.reasons else ""
            return PolicyDecision(
                allowed=False,
                reason=(
                    f"Blocked by safety policy: '{proposal.target.app_name}' is not in the "
                    f"approved app allowlist ({allowed_list}).{extra}"
                ),
                requires_confirmation=classification.requires_confirmation,
                effective_risk=classification.effective_risk,
                matched_rules=classification.matched_rules,
            )
        return PolicyDecision(
            allowed=True,
            reason=classification.reasons[0] if classification.reasons else None,
            normalized_app=normalized,
            requires_confirmation=classification.requires_confirmation,
            effective_risk=classification.effective_risk,
            matched_rules=classification.matched_rules,
        )

    return PolicyDecision(
        allowed=True,
        reason=classification.reasons[0] if classification.reasons else None,
        requires_confirmation=classification.requires_confirmation,
        effective_risk=classification.effective_risk,
        matched_rules=classification.matched_rules,
    )
