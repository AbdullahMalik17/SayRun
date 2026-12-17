"""Single approved action executor using pynput and safe allowlisted subprocess.Popen."""

from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass
from typing import Any

from pynput.keyboard import Controller as KeyboardController
from pynput.keyboard import Key
from pynput.mouse import Button
from pynput.mouse import Controller as MouseController

from sayrun.core.schemas import ProposedAction, ScreenCapture
from sayrun.safety.confirmation import SAFE_APP_ALLOWLIST, evaluate_policy


class ExecutionError(RuntimeError):
    """Raised when an approved action cannot be safely executed."""


@dataclass(frozen=True, slots=True)
class ApprovedExecutionToken:
    """Explicit confirmation proof token required by `execute_approved_action`."""

    approved: bool


_SPECIAL_KEYS: dict[str, Key] = {
    "alt": Key.alt,
    "alt_l": Key.alt_l,
    "alt_r": Key.alt_r,
    "backspace": Key.backspace,
    "caps_lock": Key.caps_lock,
    "cmd": Key.cmd,
    "ctrl": Key.ctrl,
    "control": Key.ctrl,
    "ctrl_l": Key.ctrl_l,
    "ctrl_r": Key.ctrl_r,
    "delete": Key.delete,
    "del": Key.delete,
    "down": Key.down,
    "end": Key.end,
    "enter": Key.enter,
    "return": Key.enter,
    "esc": Key.esc,
    "escape": Key.esc,
    "f1": Key.f1,
    "f2": Key.f2,
    "f3": Key.f3,
    "f4": Key.f4,
    "f5": Key.f5,
    "f6": Key.f6,
    "f7": Key.f7,
    "f8": Key.f8,
    "f9": Key.f9,
    "f10": Key.f10,
    "f11": Key.f11,
    "f12": Key.f12,
    "home": Key.home,
    "insert": Key.insert,
    "left": Key.left,
    "page_down": Key.page_down,
    "pgdn": Key.page_down,
    "page_up": Key.page_up,
    "pgup": Key.page_up,
    "right": Key.right,
    "shift": Key.shift,
    "shift_l": Key.shift_l,
    "shift_r": Key.shift_r,
    "space": Key.space,
    "tab": Key.tab,
    "up": Key.up,
    "win": Key.cmd,
    "windows": Key.cmd,
}


def execute_approved_action(
    proposal: ProposedAction,
    *,
    token: ApprovedExecutionToken,
    screenshot: ScreenCapture | None = None,
    mouse: Any | None = None,
    keyboard: Any | None = None,
    popen_fn: Any = subprocess.Popen,
) -> None:
    """Execute a single explicitly approved and policy-validated action.

    Refuses execution if `token.approved` is not strictly `True` or if policy fails.
    Never uses `shell=True`.
    """
    if not isinstance(token, ApprovedExecutionToken) or token.approved is not True:
        raise PermissionError("Refusing to execute action without explicit user approval.")

    decision = evaluate_policy(proposal)
    if not decision.allowed:
        raise ExecutionError(decision.reason or "Blocked by local safety policy.")

    if proposal.action == "open_app":
        _execute_open_app(decision.normalized_app, popen_fn=popen_fn)
        return

    if proposal.action == "click":
        if screenshot is None or proposal.target.x is None or proposal.target.y is None:
            raise ExecutionError("Click action requires screenshot metadata and target coordinates.")
        screen_x, screen_y = screenshot.to_screen_coords(proposal.target.x, proposal.target.y)
        mouse_ctrl = mouse if mouse is not None else MouseController()
        mouse_ctrl.position = (screen_x, screen_y)
        mouse_ctrl.click(Button.left, 1)
        return

    if proposal.action == "type":
        if not proposal.target.text:
            raise ExecutionError("Type action requires non-empty text.")
        if proposal.target.x is not None and proposal.target.y is not None:
            if screenshot is None:
                raise ExecutionError("Coordinate-targeted type action requires screenshot metadata.")
            screen_x, screen_y = screenshot.to_screen_coords(proposal.target.x, proposal.target.y)
            mouse_ctrl = mouse if mouse is not None else MouseController()
            mouse_ctrl.position = (screen_x, screen_y)
            mouse_ctrl.click(Button.left, 1)
        kb_ctrl = keyboard if keyboard is not None else KeyboardController()
        kb_ctrl.type(proposal.target.text)
        return

    if proposal.action == "press_key":
        if not proposal.target.key:
            raise ExecutionError("press_key action requires a key value.")
        keys = _parse_key_chord(proposal.target.key)
        kb_ctrl = keyboard if keyboard is not None else KeyboardController()
        _press_chord(kb_ctrl, keys)
        return

    raise ExecutionError(f"Unsupported action type: {proposal.action}")


def _execute_open_app(normalized_app: str | None, *, popen_fn: Any) -> None:
    if not normalized_app or normalized_app not in SAFE_APP_ALLOWLIST.values():
        raise ExecutionError("Executable is not in the Stage 1 safe allowlist.")

    resolved_path = shutil.which(normalized_app) or normalized_app
    try:
        # Never use shell=True; pass argument vector list explicitly.
        popen_fn([resolved_path], shell=False)
    except OSError as exc:
        raise ExecutionError(f"Failed to launch '{normalized_app}': {exc}") from exc


def _parse_key_chord(raw_key: str) -> list[Key | str]:
    tokens = [part.strip().lower() for part in raw_key.split("+") if part.strip()]
    if not tokens:
        raise ExecutionError(f"Invalid empty key specification: {raw_key!r}")

    parsed: list[Key | str] = []
    for token in tokens:
        if token in _SPECIAL_KEYS:
            parsed.append(_SPECIAL_KEYS[token])
        elif len(token) == 1:
            parsed.append(token)
        else:
            raise ExecutionError(f"Unsupported key token in press_key: {token!r}")
    return parsed


def _press_chord(kb_ctrl: Any, keys: list[Key | str]) -> None:
    if len(keys) == 1:
        kb_ctrl.press(keys[0])
        kb_ctrl.release(keys[0])
        return

    modifiers, final_key = keys[:-1], keys[-1]
    pressed_modifiers: list[Key | str] = []
    try:
        for mod in modifiers:
            kb_ctrl.press(mod)
            pressed_modifiers.append(mod)
        kb_ctrl.press(final_key)
        kb_ctrl.release(final_key)
    finally:
        for mod in reversed(pressed_modifiers):
            kb_ctrl.release(mod)
