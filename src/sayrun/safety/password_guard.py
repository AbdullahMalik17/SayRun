"""Windows UI Automation focused-element password/secret field blocker."""

from __future__ import annotations

import ctypes
import sys
import uuid
from collections.abc import Callable
from ctypes import wintypes
from dataclasses import dataclass

from sayrun.safety.policy import is_credential_indicator

# Windows UI Automation COM CLSID/IID constants.
_CLSID_CUIAutomation = uuid.UUID("{ff48dba4-60ef-4201-aa87-54103eef594e}")
_IID_IUIAutomation = uuid.UUID("{30cbe57d-d9d0-452a-ab13-7ac5ac4825ee}")

_CLSCTX_INPROC_SERVER = 0x1
_COINIT_APARTMENTTHREADED = 0x2
_RPC_E_CHANGED_MODE = 0x80010106

# COM vtable slot indices from UIAutomationClient.h.
_VTABLE_RELEASE = 2
_UIA_GET_FOCUSED_ELEMENT = 8
_ELEM_GET_CURRENT_NAME = 23
_ELEM_GET_CURRENT_AUTOMATION_ID = 29
_ELEM_GET_CURRENT_IS_PASSWORD = 35


class PasswordFieldBlockedError(PermissionError):
    """Raised when a `type` action is hard-blocked due to a focused password/secret field."""


@dataclass(frozen=True, slots=True)
class FocusedElementInfo:
    """Privacy-safe metadata describing the currently focused UI Automation element."""

    name: str = ""
    automation_id: str = ""
    is_password: bool = False


@dataclass(frozen=True, slots=True)
class PasswordCheckResult:
    """Outcome of checking the currently focused UI element before typing."""

    blocked: bool
    reason: str | None = None
    element: FocusedElementInfo | None = None


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]

    @classmethod
    def from_uuid(cls, value: uuid.UUID) -> _GUID:
        raw = value.bytes_le
        data4 = (ctypes.c_ubyte * 8).from_buffer_copy(raw[8:16])
        return cls(
            Data1=int.from_bytes(raw[0:4], "little"),
            Data2=int.from_bytes(raw[4:6], "little"),
            Data3=int.from_bytes(raw[6:8], "little"),
            Data4=data4,
        )


def _vtable_method(obj_ptr: ctypes.c_void_p, index: int, restype: type, *argtypes: type):
    vtable = ctypes.cast(
        ctypes.cast(obj_ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents,
        ctypes.POINTER(ctypes.c_void_p),
    )
    fn_type = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
    return fn_type(vtable[index])


def _read_bstr_property(oleaut32: ctypes.WinDLL, elem_ptr: ctypes.c_void_p, slot: int) -> str:
    bstr = ctypes.c_void_p()
    getter = _vtable_method(elem_ptr, slot, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p))
    hr = getter(elem_ptr, ctypes.byref(bstr))
    if hr != 0 or not bstr.value:
        return ""
    try:
        return ctypes.wstring_at(bstr.value) or ""
    finally:
        oleaut32.SysFreeString(bstr)


def _release_com(obj_ptr: ctypes.c_void_p) -> None:
    if not obj_ptr.value:
        return
    try:
        release = _vtable_method(obj_ptr, _VTABLE_RELEASE, wintypes.ULONG)
        release(obj_ptr)
    except Exception:  # noqa: BLE001, S110 — cleanup must not mask blocker outcome
        pass


def get_focused_uia_element() -> FocusedElementInfo | None:
    """Query the currently focused Windows UI Automation element via COM.

    Returns `FocusedElementInfo` on Windows when accessible, or `None` if unavailable.
    Never reads or returns the element's text/value payload.
    """
    if sys.platform != "win32":
        return None

    windll = getattr(ctypes, "windll", None)
    if windll is None:
        return None

    ole32 = windll.ole32
    oleaut32 = windll.oleaut32
    oleaut32.SysFreeString.argtypes = [ctypes.c_void_p]
    oleaut32.SysFreeString.restype = None

    hr_init = ole32.CoInitializeEx(None, _COINIT_APARTMENTTHREADED)
    should_uninit = hr_init in (0, 1)
    if hr_init < 0 and (hr_init & 0xFFFFFFFF) != _RPC_E_CHANGED_MODE:
        return None

    uia_ptr = ctypes.c_void_p()
    elem_ptr = ctypes.c_void_p()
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

        hr_create = ole32.CoCreateInstance(
            ctypes.byref(clsid),
            None,
            _CLSCTX_INPROC_SERVER,
            ctypes.byref(iid),
            ctypes.byref(uia_ptr),
        )
        if hr_create != 0 or not uia_ptr.value:
            return None

        get_focused = _vtable_method(
            uia_ptr,
            _UIA_GET_FOCUSED_ELEMENT,
            ctypes.c_long,
            ctypes.POINTER(ctypes.c_void_p),
        )
        hr_focus = get_focused(uia_ptr, ctypes.byref(elem_ptr))
        if hr_focus != 0 or not elem_ptr.value:
            return None

        is_pw = wintypes.BOOL(False)
        get_is_pw = _vtable_method(
            elem_ptr,
            _ELEM_GET_CURRENT_IS_PASSWORD,
            ctypes.c_long,
            ctypes.POINTER(wintypes.BOOL),
        )
        hr_pw = get_is_pw(elem_ptr, ctypes.byref(is_pw))

        name = _read_bstr_property(oleaut32, elem_ptr, _ELEM_GET_CURRENT_NAME)
        automation_id = _read_bstr_property(oleaut32, elem_ptr, _ELEM_GET_CURRENT_AUTOMATION_ID)

        return FocusedElementInfo(
            name=name,
            automation_id=automation_id,
            is_password=bool(hr_pw == 0 and is_pw.value),
        )
    except Exception:  # noqa: BLE001 — fail gracefully when UIA COM is unavailable
        return None
    finally:
        _release_com(elem_ptr)
        _release_com(uia_ptr)
        if should_uninit:
            ole32.CoUninitialize()


def check_focused_element_for_password(
    *,
    focus_inspector_fn: Callable[[], FocusedElementInfo | None] = get_focused_uia_element,
) -> PasswordCheckResult:
    """Inspect the currently focused UI element and hard-block password/PIN/OTP/secret fields."""
    element = focus_inspector_fn()
    if element is None:
        return PasswordCheckResult(blocked=False, element=None)

    if element.is_password:
        return PasswordCheckResult(
            blocked=True,
            reason="Hard-blocked: focused UI element reports IsPassword=True.",
            element=element,
        )

    if is_credential_indicator(element.name):
        return PasswordCheckResult(
            blocked=True,
            reason=(
                "Hard-blocked: focused UI element Name indicates a "
                "password, PIN, OTP, or secret field."
            ),
            element=element,
        )

    if is_credential_indicator(element.automation_id):
        return PasswordCheckResult(
            blocked=True,
            reason=(
                "Hard-blocked: focused UI element AutomationId indicates a "
                "password, PIN, OTP, or secret field."
            ),
            element=element,
        )

    return PasswordCheckResult(blocked=False, element=element)
