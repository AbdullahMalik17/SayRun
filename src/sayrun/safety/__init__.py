"""Safety policy checks, kill switch, confirmation wall, and credential-field protection."""

from sayrun.safety.kill_switch import (
    DEFAULT_KILL_HOTKEY,
    KillSwitch,
    KillSwitchTriggeredError,
)
from sayrun.safety.password_guard import (
    FocusedElementInfo,
    PasswordCheckResult,
    PasswordFieldBlockedError,
    check_focused_element_for_password,
    get_focused_uia_element,
)
from sayrun.safety.policy import (
    DESTRUCTIVE_LABEL_KEYWORDS,
    FILE_DELETION_SHORTCUTS,
    SAFE_APP_ALLOWLIST,
    SHELL_EXECUTABLES,
    PolicyClassification,
    PolicyDecision,
    classify_action,
    evaluate_policy,
)
from sayrun.safety.prompt_guard import (
    UNTRUSTED_DATA_CLOSE_TAG,
    UNTRUSTED_DATA_OPEN_TAG,
    UNTRUSTED_DATA_SYSTEM_INSTRUCTION,
    sanitize_untrusted_text,
    wrap_untrusted_ui_data,
)

__all__ = [
    "DEFAULT_KILL_HOTKEY",
    "DESTRUCTIVE_LABEL_KEYWORDS",
    "FILE_DELETION_SHORTCUTS",
    "SAFE_APP_ALLOWLIST",
    "SHELL_EXECUTABLES",
    "UNTRUSTED_DATA_CLOSE_TAG",
    "UNTRUSTED_DATA_OPEN_TAG",
    "UNTRUSTED_DATA_SYSTEM_INSTRUCTION",
    "FocusedElementInfo",
    "KillSwitch",
    "KillSwitchTriggeredError",
    "PasswordCheckResult",
    "PasswordFieldBlockedError",
    "PolicyClassification",
    "PolicyDecision",
    "check_focused_element_for_password",
    "classify_action",
    "evaluate_policy",
    "get_focused_uia_element",
    "sanitize_untrusted_text",
    "wrap_untrusted_ui_data",
]
