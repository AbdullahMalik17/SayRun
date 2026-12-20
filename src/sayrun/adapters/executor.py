"""Approved action executor using pynput and safe allowlisted subprocess.Popen."""

from __future__ import annotations

import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pynput.keyboard import Controller as KeyboardController
from pynput.keyboard import Key
from pynput.mouse import Button
from pynput.mouse import Controller as MouseController

from sayrun.adapters.uia import UIElementRef, focus_or_click_uia_element
from sayrun.adapters.win32_utils import (
    bring_window_to_foreground,
    get_foreground_hwnd,
    get_root_window_at_point,
    get_window_class,
    get_window_rect,
    list_visible_windows_by_class,
    read_child_edit_texts,
)
from sayrun.core.schemas import ProposedAction, ScreenCapture
from sayrun.core.waits import wait_for_focus_change, wait_for_window_created, wait_until
from sayrun.observability.action_logger import DEFAULT_LOG_PATH, append_security_event
from sayrun.safety.confirmation import SAFE_APP_ALLOWLIST, evaluate_policy
from sayrun.safety.kill_switch import KillSwitchTriggeredError
from sayrun.safety.password_guard import (
    FocusedElementInfo,
    PasswordFieldBlockedError,
    check_focused_element_for_password,
    get_focused_uia_element,
)


class ExecutionError(RuntimeError):
    """Raised when an approved action cannot be safely executed."""


@dataclass(frozen=True, slots=True)
class ApprovedExecutionToken:
    """Explicit confirmation proof token required by `execute_approved_action`."""

    approved: bool


_APP_WINDOW_CLASSES: dict[str, tuple[str, ...]] = {
    "notepad.exe": ("Notepad",),
}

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


def _resolve_safe_type_click_coords(
    proposal: ProposedAction,
    screen_x: int,
    screen_y: int,
) -> tuple[int, int]:
    """Prevent an inaccurate model click from escaping an already-focused target window."""
    if sys.platform != "win32":
        return screen_x, screen_y

    fg_hwnd = get_foreground_hwnd()
    if not fg_hwnd:
        return screen_x, screen_y

    fg_class = get_window_class(fg_hwnd).lower()
    target_label = proposal.target.label.lower()
    if fg_class and fg_class in target_label:
        hit_root = get_root_window_at_point(screen_x, screen_y)
        if hit_root != fg_hwnd:
            rect = get_window_rect(fg_hwnd)
            if rect is not None:
                left, top, right, bottom = rect
                return ((left + right) // 2, (top + bottom) // 2)
    return screen_x, screen_y


def _enforce_password_field_blocker(
    proposal: ProposedAction,
    *,
    focus_inspector_fn: Callable[[], FocusedElementInfo | None],
    security_log_path: Path | str,
) -> None:
    """Query the currently focused UIA element before any `type` action and hard-block secrets."""
    check = check_focused_element_for_password(focus_inspector_fn=focus_inspector_fn)
    if not check.blocked:
        return

    reason = check.reason or "Hard-blocked: focused UI element is a password or secret field."
    elem = check.element
    append_security_event(
        event_type="password_field_blocked",
        reason=reason,
        action=proposal.action,
        target_label=proposal.target.label,
        element_name=elem.name if elem is not None else None,
        element_automation_id=elem.automation_id if elem is not None else None,
        is_password=elem.is_password if elem is not None else None,
        log_path=security_log_path,
    )
    raise PasswordFieldBlockedError(reason)


def execute_approved_action(
    proposal: ProposedAction,
    *,
    token: ApprovedExecutionToken,
    screenshot: ScreenCapture | None = None,
    element_ref: UIElementRef | None = None,
    mouse: Any | None = None,
    keyboard: Any | None = None,
    popen_fn: Any = subprocess.Popen,
    stop_event: threading.Event | None = None,
    focus_inspector_fn: Callable[[], FocusedElementInfo | None] | None = None,
    security_log_path: Path | str = DEFAULT_LOG_PATH,
) -> None:
    """Execute a single explicitly approved and policy-validated action.

    Refuses execution if `token.approved` is not strictly `True`, if `stop_event` is set,
    if policy fails, or if a `type` action targets a password/PIN/OTP/secret field.
    Never uses `shell=True`.
    """
    if stop_event is not None and stop_event.is_set():
        raise KillSwitchTriggeredError("Execution aborted: global kill switch is active.")

    if not isinstance(token, ApprovedExecutionToken) or token.approved is not True:
        raise PermissionError("Refusing to execute action without explicit user approval.")

    decision = evaluate_policy(proposal)
    if not decision.allowed:
        raise ExecutionError(decision.reason or "Blocked by local safety policy.")

    if proposal.action == "open_app":
        _execute_open_app(decision.normalized_app, popen_fn=popen_fn, stop_event=stop_event)
        return

    if proposal.action == "click":
        if element_ref is not None:
            is_live_input = mouse is None and keyboard is None
            inspector = (
                focus_inspector_fn
                if focus_inspector_fn is not None
                else (get_focused_uia_element if is_live_input else None)
            )
            focus_or_click_uia_element(
                element_ref,
                mouse=mouse,
                focus_inspector_fn=inspector,
            )
            return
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
        is_live_input = mouse is None and keyboard is None
        inspector = (
            focus_inspector_fn
            if focus_inspector_fn is not None
            else (get_focused_uia_element if is_live_input else None)
        )
        if inspector is not None:
            _enforce_password_field_blocker(
                proposal,
                focus_inspector_fn=inspector,
                security_log_path=security_log_path,
            )
        if is_live_input and "notepad" in proposal.target.label.lower():
            cur_fg = get_foreground_hwnd()
            if get_window_class(cur_fg) != "Notepad":
                notepads = list_visible_windows_by_class(("Notepad",))
                if notepads and bring_window_to_foreground(notepads[0].hwnd):
                    wait_for_focus_change(
                        get_foreground_hwnd,
                        notepads[0].hwnd,
                        timeout_s=0.15,
                        poll_interval_s=0.008,
                        stop_event=stop_event,
                    )
        if element_ref is not None and proposal.target.x is None and proposal.target.y is None:
            focus_or_click_uia_element(
                element_ref,
                mouse=mouse,
                focus_inspector_fn=inspector,
            )
            if inspector is not None:
                _enforce_password_field_blocker(
                    proposal,
                    focus_inspector_fn=inspector,
                    security_log_path=security_log_path,
                )
        elif proposal.target.x is not None and proposal.target.y is not None:
            if screenshot is None:
                raise ExecutionError("Coordinate-targeted type action requires screenshot metadata.")
            screen_x, screen_y = screenshot.to_screen_coords(proposal.target.x, proposal.target.y)
            if is_live_input:
                screen_x, screen_y = _resolve_safe_type_click_coords(proposal, screen_x, screen_y)
            if stop_event is not None and stop_event.is_set():
                raise KillSwitchTriggeredError("Execution aborted: global kill switch is active.")
            mouse_ctrl = mouse if mouse is not None else MouseController()
            mouse_ctrl.position = (screen_x, screen_y)
            mouse_ctrl.click(Button.left, 1)
            if is_live_input:
                target_root = get_root_window_at_point(screen_x, screen_y)
                if target_root is not None:
                    wait_for_focus_change(
                        get_foreground_hwnd,
                        target_root,
                        timeout_s=0.08,
                        poll_interval_s=0.008,
                        stop_event=stop_event,
                    )
            # Re-check focused element after click before sending any keystrokes.
            if inspector is not None:
                _enforce_password_field_blocker(
                    proposal,
                    focus_inspector_fn=inspector,
                    security_log_path=security_log_path,
                )
        if stop_event is not None and stop_event.is_set():
            raise KillSwitchTriggeredError("Execution aborted: global kill switch is active.")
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


def _list_ready_app_windows(window_classes: tuple[str, ...]) -> set[int]:
    """Return visible Win32 top-level HWNDs matching `window_classes` with non-empty rects."""
    return {w.hwnd for w in list_visible_windows_by_class(window_classes)}


def _wait_for_launched_app_window(
    normalized_app: str,
    existing_hwnds: set[int],
    *,
    timeout_s: float = 4.0,
    stop_event: threading.Event | None = None,
) -> None:
    """Wait via event-driven polling until a launched allowlisted window is ready and focused."""
    window_classes = _APP_WINDOW_CLASSES.get(normalized_app)
    if sys.platform != "win32" or not window_classes:
        return

    deadline = time.perf_counter() + timeout_s
    target_hwnd = wait_for_window_created(
        lambda: _list_ready_app_windows(window_classes),
        existing_hwnds,
        timeout_s=timeout_s,
        poll_interval_s=0.015,
        stop_event=stop_event,
    )

    if target_hwnd is not None:
        if normalized_app == "notepad.exe":
            remaining = max(0.0, deadline - time.perf_counter())
            wait_until(
                lambda: len(read_child_edit_texts(target_hwnd)) > 0,
                timeout_s=remaining,
                poll_interval_s=0.015,
                stop_event=stop_event,
            )
        bring_window_to_foreground(target_hwnd)
        wait_for_focus_change(
            get_foreground_hwnd,
            target_hwnd,
            timeout_s=0.25,
            poll_interval_s=0.008,
            stop_event=stop_event,
        )


def _execute_open_app(
    normalized_app: str | None,
    *,
    popen_fn: Any,
    stop_event: threading.Event | None = None,
) -> None:
    if not normalized_app or normalized_app not in SAFE_APP_ALLOWLIST.values():
        raise ExecutionError("Executable is not in the Stage 1 safe allowlist.")

    is_real_popen = popen_fn is subprocess.Popen
    existing_hwnds = (
        _list_ready_app_windows(_APP_WINDOW_CLASSES.get(normalized_app, ()))
        if is_real_popen
        else set()
    )
    if is_real_popen and existing_hwnds:
        target_hwnd = next(iter(existing_hwnds))
        bring_window_to_foreground(target_hwnd)
        wait_for_focus_change(
            get_foreground_hwnd,
            target_hwnd,
            timeout_s=0.2,
            poll_interval_s=0.008,
            stop_event=stop_event,
        )
        return

    resolved_path = shutil.which(normalized_app) or normalized_app
    try:
        # Never use shell=True; pass argument vector list explicitly.
        popen_fn([resolved_path], shell=False)
    except OSError as exc:
        raise ExecutionError(f"Failed to launch '{normalized_app}': {exc}") from exc

    if is_real_popen:
        _wait_for_launched_app_window(normalized_app, existing_hwnds, stop_event=stop_event)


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
