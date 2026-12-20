"""Windows UI Automation tree-first perception and element-reference interaction (Stage 5).

Reads interactive elements (`AutomationId`, `Name`, `ControlType`, bounding box, `IsPassword`)
from the active window via Windows UI Automation COM without pulling typed text/value payloads.
Falls back to downscaled screenshots only when UIA cannot locate the target.
"""

from __future__ import annotations

import ctypes
import sys
from collections.abc import Callable
from ctypes import wintypes
from dataclasses import dataclass
from typing import Any

from pynput.mouse import Button
from pynput.mouse import Controller as MouseController

from sayrun.adapters.win32_utils import WinRect, get_foreground_hwnd, get_window_class
from sayrun.core.schemas import ScreenCapture
from sayrun.safety.password_guard import (
    _CLSCTX_INPROC_SERVER,
    _COINIT_APARTMENTTHREADED,
    _ELEM_GET_CURRENT_AUTOMATION_ID,
    _ELEM_GET_CURRENT_IS_PASSWORD,
    _ELEM_GET_CURRENT_NAME,
    _GUID,
    _RPC_E_CHANGED_MODE,
    FocusedElementInfo,
    PasswordFieldBlockedError,
    _CLSID_CUIAutomation,
    _IID_IUIAutomation,
    _read_bstr_property,
    _release_com,
    _vtable_method,
    check_focused_element_for_password,
)
from sayrun.safety.policy import is_credential_indicator

# Additional COM vtable slots from UIAutomationClient.h.
_UIA_ELEMENT_FROM_HANDLE = 6
_UIA_GET_CONTROL_VIEW_WALKER = 14
_WALKER_GET_FIRST_CHILD = 4
_WALKER_GET_NEXT_SIBLING = 6
_ELEM_SET_FOCUS = 3
_ELEM_GET_CURRENT_CONTROL_TYPE = 21
_ELEM_GET_CURRENT_BOUNDING_RECT = 43

# Windows UI Automation ControlType IDs for interactive desktop elements.
CONTROL_TYPE_NAMES: dict[int, str] = {
    50000: "Button",
    50002: "CheckBox",
    50003: "ComboBox",
    50004: "Edit",
    50005: "Hyperlink",
    50007: "ListItem",
    50008: "List",
    50011: "MenuItem",
    50013: "RadioButton",
    50016: "Slider",
    50019: "TabItem",
    50024: "TreeItem",
    50030: "Document",
    50032: "Window",
    50033: "Pane",
}

INTERACTIVE_CONTROL_TYPES: frozenset[str] = frozenset(
    {
        "Button",
        "CheckBox",
        "ComboBox",
        "Edit",
        "Hyperlink",
        "ListItem",
        "MenuItem",
        "RadioButton",
        "Slider",
        "TabItem",
        "TreeItem",
        "Document",
    }
)


@dataclass(frozen=True, slots=True)
class UIElementRef:
    """Privacy-safe reference to a UI Automation element in the active window."""

    automation_id: str = ""
    name: str = ""
    control_type: str = ""
    control_type_id: int = 0
    bounding_box: tuple[int, int, int, int] = (0, 0, 0, 0)
    is_password: bool = False
    hwnd: int | None = None

    @property
    def center(self) -> tuple[int, int]:
        """Return the physical screen pixel center `(x, y)` of the element's bounding box."""
        left, top, right, bottom = self.bounding_box
        return ((left + right) // 2, (top + bottom) // 2)

    @property
    def has_valid_bounds(self) -> bool:
        """Return True when the bounding box has positive width and height."""
        left, top, right, bottom = self.bounding_box
        return right > left and bottom > top


@dataclass(frozen=True, slots=True)
class UITreeSnapshot:
    """Compact snapshot of interactive UI Automation elements for a window."""

    hwnd: int | None
    window_title: str
    window_class: str
    elements: tuple[UIElementRef, ...]
    source: str = "uia"

    def is_empty(self) -> bool:
        return len(self.elements) == 0


@dataclass(frozen=True, slots=True)
class PerceptionResult:
    """Result of UIA tree-first observation with optional downscaled screenshot fallback."""

    tree: UITreeSnapshot
    target_element: UIElementRef | None
    screenshot: ScreenCapture | None
    used_screenshot_fallback: bool
    reason: str = ""


def _read_element_ref(
    oleaut32: Any,
    elem_ptr: ctypes.c_void_p,
    hwnd: int | None,
) -> UIElementRef:
    """Read safe structural metadata from a COM `IUIAutomationElement` pointer."""
    ct_id = ctypes.c_int(0)
    get_ct = _vtable_method(
        elem_ptr,
        _ELEM_GET_CURRENT_CONTROL_TYPE,
        ctypes.c_long,
        ctypes.POINTER(ctypes.c_int),
    )
    hr_ct = get_ct(elem_ptr, ctypes.byref(ct_id))
    control_type_id = int(ct_id.value) if hr_ct == 0 else 0
    control_type = CONTROL_TYPE_NAMES.get(control_type_id, f"Control({control_type_id})")

    is_pw = wintypes.BOOL(False)
    get_is_pw = _vtable_method(
        elem_ptr,
        _ELEM_GET_CURRENT_IS_PASSWORD,
        ctypes.c_long,
        ctypes.POINTER(wintypes.BOOL),
    )
    hr_pw = get_is_pw(elem_ptr, ctypes.byref(is_pw))

    rect = WinRect()
    get_rect = _vtable_method(
        elem_ptr,
        _ELEM_GET_CURRENT_BOUNDING_RECT,
        ctypes.c_long,
        ctypes.POINTER(WinRect),
    )
    hr_rect = get_rect(elem_ptr, ctypes.byref(rect))
    bbox = (
        (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))
        if hr_rect == 0
        else (0, 0, 0, 0)
    )

    name = _read_bstr_property(oleaut32, elem_ptr, _ELEM_GET_CURRENT_NAME)
    automation_id = _read_bstr_property(oleaut32, elem_ptr, _ELEM_GET_CURRENT_AUTOMATION_ID)

    # Never expose raw password/credential field labels if flagged as password.
    is_password = bool(hr_pw == 0 and is_pw.value) or is_credential_indicator(name) or is_credential_indicator(automation_id)

    return UIElementRef(
        automation_id=automation_id,
        name=name,
        control_type=control_type,
        control_type_id=control_type_id,
        bounding_box=bbox,
        is_password=is_password,
        hwnd=hwnd,
    )


def _walk_uia_subtree(
    oleaut32: Any,
    walker_ptr: ctypes.c_void_p,
    node_ptr: ctypes.c_void_p,
    *,
    hwnd: int | None,
    depth: int,
    max_depth: int,
    max_elements: int,
    out: list[UIElementRef],
    interactive_only: bool,
) -> None:
    if depth > max_depth or len(out) >= max_elements:
        return

    get_first_child = _vtable_method(
        walker_ptr,
        _WALKER_GET_FIRST_CHILD,
        ctypes.c_long,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
    )
    get_next_sibling = _vtable_method(
        walker_ptr,
        _WALKER_GET_NEXT_SIBLING,
        ctypes.c_long,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
    )

    child_ptr = ctypes.c_void_p()
    hr = get_first_child(walker_ptr, node_ptr, ctypes.byref(child_ptr))
    while hr == 0 and child_ptr.value and len(out) < max_elements:
        current = child_ptr
        try:
            ref = _read_element_ref(oleaut32, current, hwnd)
            include = (not interactive_only) or (ref.control_type in INTERACTIVE_CONTROL_TYPES)
            if include and (ref.name or ref.automation_id or ref.control_type in ("Edit", "Document")):
                out.append(ref)
            if depth < max_depth and len(out) < max_elements:
                _walk_uia_subtree(
                    oleaut32,
                    walker_ptr,
                    current,
                    hwnd=hwnd,
                    depth=depth + 1,
                    max_depth=max_depth,
                    max_elements=max_elements,
                    out=out,
                    interactive_only=interactive_only,
                )
            next_ptr = ctypes.c_void_p()
            hr = get_next_sibling(walker_ptr, current, ctypes.byref(next_ptr))
            child_ptr = next_ptr
        finally:
            _release_com(current)


def read_active_window_uia_tree(
    *,
    hwnd: int | None = None,
    max_elements: int = 64,
    max_depth: int = 5,
    interactive_only: bool = True,
) -> UITreeSnapshot:
    """Read interactive elements from the active (or specified) window via Windows UIA COM.

    Never reads element text/value payloads. Returns an empty `UITreeSnapshot` gracefully
    on non-Windows platforms or when UIA COM is unavailable.
    """
    target_hwnd = hwnd if hwnd is not None else get_foreground_hwnd()
    win_class = get_window_class(target_hwnd) if target_hwnd else ""

    if sys.platform != "win32" or not target_hwnd:
        return UITreeSnapshot(
            hwnd=target_hwnd,
            window_title="",
            window_class=win_class,
            elements=(),
            source="unavailable",
        )

    windll = getattr(ctypes, "windll", None)
    if windll is None:
        return UITreeSnapshot(
            hwnd=target_hwnd,
            window_title="",
            window_class=win_class,
            elements=(),
            source="unavailable",
        )

    ole32 = windll.ole32
    oleaut32 = windll.oleaut32
    oleaut32.SysFreeString.argtypes = [ctypes.c_void_p]
    oleaut32.SysFreeString.restype = None

    hr_init = ole32.CoInitializeEx(None, _COINIT_APARTMENTTHREADED)
    should_uninit = hr_init in (0, 1)
    if hr_init < 0 and (hr_init & 0xFFFFFFFF) != _RPC_E_CHANGED_MODE:
        return UITreeSnapshot(
            hwnd=target_hwnd,
            window_title="",
            window_class=win_class,
            elements=(),
            source="unavailable",
        )

    uia_ptr = ctypes.c_void_p()
    root_ptr = ctypes.c_void_p()
    walker_ptr = ctypes.c_void_p()
    elements: list[UIElementRef] = []
    window_title = ""

    try:
        clsid = _GUID.from_uuid(_CLSID_CUIAutomation)
        iid = _GUID.from_uuid(_IID_IUIAutomation)
        ole32.CoCreateInstance.argtypes = [
            ctypes.POINTER(_GUID),
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(_GUID),
            ctypes.POINTER(ctypes.c_void_p),
        ]
        ole32.CoCreateInstance.restype = ctypes.c_long

        if (
            ole32.CoCreateInstance(
                ctypes.byref(clsid),
                None,
                _CLSCTX_INPROC_SERVER,
                ctypes.byref(iid),
                ctypes.byref(uia_ptr),
            )
            != 0
            or not uia_ptr.value
        ):
            return UITreeSnapshot(
                hwnd=target_hwnd,
                window_title="",
                window_class=win_class,
                elements=(),
                source="unavailable",
            )

        elem_from_hwnd = _vtable_method(
            uia_ptr,
            _UIA_ELEMENT_FROM_HANDLE,
            ctypes.c_long,
            wintypes.HWND,
            ctypes.POINTER(ctypes.c_void_p),
        )
        if (
            elem_from_hwnd(uia_ptr, wintypes.HWND(target_hwnd), ctypes.byref(root_ptr)) != 0
            or not root_ptr.value
        ):
            return UITreeSnapshot(
                hwnd=target_hwnd,
                window_title="",
                window_class=win_class,
                elements=(),
                source="unavailable",
            )

        window_title = _read_bstr_property(oleaut32, root_ptr, _ELEM_GET_CURRENT_NAME)

        get_walker = _vtable_method(
            uia_ptr,
            _UIA_GET_CONTROL_VIEW_WALKER,
            ctypes.c_long,
            ctypes.POINTER(ctypes.c_void_p),
        )
        if get_walker(uia_ptr, ctypes.byref(walker_ptr)) == 0 and walker_ptr.value:
            _walk_uia_subtree(
                oleaut32,
                walker_ptr,
                root_ptr,
                hwnd=target_hwnd,
                depth=0,
                max_depth=max_depth,
                max_elements=max_elements,
                out=elements,
                interactive_only=interactive_only,
            )

        return UITreeSnapshot(
            hwnd=target_hwnd,
            window_title=window_title,
            window_class=win_class,
            elements=tuple(elements),
            source="uia",
        )
    except Exception:  # noqa: BLE001 — degrade gracefully to screenshot fallback
        return UITreeSnapshot(
            hwnd=target_hwnd,
            window_title=window_title,
            window_class=win_class,
            elements=tuple(elements),
            source="uia_error",
        )
    finally:
        _release_com(walker_ptr)
        _release_com(root_ptr)
        _release_com(uia_ptr)
        if should_uninit:
            ole32.CoUninitialize()


def find_uia_element(
    snapshot: UITreeSnapshot,
    *,
    automation_id: str | None = None,
    name: str | None = None,
    control_type: str | None = None,
) -> UIElementRef | None:
    """Locate an interactive UIA element reference inside `snapshot`.

    Prioritizes:
    1. Exact `automation_id` match
    2. Exact case-insensitive `name` match (optionally narrowed by `control_type`)
    3. Substring `name` match (optionally narrowed by `control_type`)
    4. First element matching `control_type` when only `control_type` is specified
    """
    if not snapshot.elements:
        return None

    target_aid = automation_id.strip().lower() if automation_id else None
    target_name = name.strip().lower() if name else None
    target_ct = control_type.strip().lower() if control_type else None

    if target_aid:
        for elem in snapshot.elements:
            if elem.automation_id.strip().lower() == target_aid and (
                target_ct is None or elem.control_type.lower() == target_ct
            ):
                return elem

    if target_name:
        for elem in snapshot.elements:
            if elem.name.strip().lower() == target_name and (
                target_ct is None or elem.control_type.lower() == target_ct
            ):
                return elem
        for elem in snapshot.elements:
            if target_name in elem.name.strip().lower() and (
                target_ct is None or elem.control_type.lower() == target_ct
            ):
                return elem

    if target_ct and not target_aid and not target_name:
        for elem in snapshot.elements:
            if elem.control_type.lower() == target_ct:
                return elem

    return None


def format_uia_tree_for_prompt(snapshot: UITreeSnapshot, *, max_items: int = 32) -> str:
    """Format a compact, privacy-safe summary of UIA elements for untrusted-data prompt blocks."""
    header = f"Active window (UIA): title={snapshot.window_title!r}, class={snapshot.window_class!r}"
    if not snapshot.elements:
        return f"{header}\nInteractive UIA elements: none detected."

    lines = [header, f"Interactive UIA elements ({min(len(snapshot.elements), max_items)} of {len(snapshot.elements)}):"]
    for idx, elem in enumerate(snapshot.elements[:max_items]):
        safe_name = "[REDACTED_PASSWORD_FIELD]" if elem.is_password else elem.name
        safe_aid = "[REDACTED]" if elem.is_password else elem.automation_id
        lines.append(
            f"  [{idx}] type={elem.control_type} name={safe_name!r} "
            f"automation_id={safe_aid!r} bbox={elem.bounding_box} is_password={elem.is_password}"
        )
    return "\n".join(lines)


def focus_or_click_uia_element(
    element: UIElementRef,
    *,
    mouse: Any | None = None,
    focus_inspector_fn: Callable[[], FocusedElementInfo | None] | None = None,
) -> tuple[int, int]:
    """Click/focus a UIA element reference by its bounding box center.

    Hard-blocks any element reporting `is_password=True` or credential indicator metadata.
    """
    if (
        element.is_password
        or is_credential_indicator(element.name)
        or is_credential_indicator(element.automation_id)
    ):
        raise PasswordFieldBlockedError(
            "Hard-blocked: cannot click or focus a password/credential UIA element."
        )

    if focus_inspector_fn is not None:
        check = check_focused_element_for_password(focus_inspector_fn=focus_inspector_fn)
        if check.blocked:
            raise PasswordFieldBlockedError(
                check.reason or "Hard-blocked: focused UI element is a password or secret field."
            )

    if not element.has_valid_bounds:
        raise ValueError(
            f"UIA element {element.name or element.automation_id or element.control_type!r} "
            "has empty bounding box."
        )

    cx, cy = element.center
    mouse_ctrl = mouse if mouse is not None else MouseController()
    mouse_ctrl.position = (cx, cy)
    mouse_ctrl.click(Button.left, 1)
    return (cx, cy)


class UIAFirstObserver:
    """Tree-first observer that queries Windows UIA first and falls back to screenshots only on miss."""

    def __init__(
        self,
        *,
        tree_reader_fn: Callable[[], UITreeSnapshot] = read_active_window_uia_tree,
        screenshot_fn: Callable[[], ScreenCapture | None] | None = None,
    ) -> None:
        self.tree_reader_fn = tree_reader_fn
        self.screenshot_fn = screenshot_fn
        self.uia_hits = 0
        self.screenshot_fallbacks = 0

    def observe(
        self,
        *,
        automation_id: str | None = None,
        name: str | None = None,
        control_type: str | None = None,
        force_screenshot: bool = False,
    ) -> PerceptionResult:
        """Observe the active window using UIA first; invoke screenshot fallback only when needed."""
        tree = self.tree_reader_fn()
        want_lookup = any((automation_id, name, control_type))
        target = (
            find_uia_element(
                tree,
                automation_id=automation_id,
                name=name,
                control_type=control_type,
            )
            if want_lookup
            else None
        )

        # If we found the target element OR we have a non-empty UIA tree and didn't request a screenshot.
        if not force_screenshot and (target is not None or (not want_lookup and not tree.is_empty())):
            self.uia_hits += 1
            return PerceptionResult(
                tree=tree,
                target_element=target,
                screenshot=None,
                used_screenshot_fallback=False,
                reason="Located via UIA tree" if target is not None else "UIA tree available",
            )

        # Fall back to downscaled screenshot when UIA cannot locate target or tree is empty.
        screenshot: ScreenCapture | None = None
        if self.screenshot_fn is not None:
            screenshot = self.screenshot_fn()
        self.screenshot_fallbacks += 1
        return PerceptionResult(
            tree=tree,
            target_element=None,
            screenshot=screenshot,
            used_screenshot_fallback=True,
            reason=(
                "Forced screenshot fallback"
                if force_screenshot
                else "UIA could not locate target; fell back to screenshot"
            ),
        )
