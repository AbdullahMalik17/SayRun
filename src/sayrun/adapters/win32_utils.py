"""64-bit safe Win32 `ctypes.wintypes` window inspection and focus helpers for Windows 10/11."""

from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes
from dataclasses import dataclass

_GA_ROOT = 2
_SW_SHOW = 5
_SW_RESTORE = 9
_SWP_NOSIZE = 0x0001
_SWP_NOMOVE = 0x0002
_SWP_SHOWWINDOW = 0x0040
_HWND_TOPMOST = wintypes.HWND(-1)
_HWND_NOTOPMOST = wintypes.HWND(-2)
_WM_SETTEXT = 0x000C
_WM_GETTEXT = 0x000D
_WM_GETTEXTLENGTH = 0x000E
_WM_CLOSE = 0x0010


class WinRect(ctypes.Structure):
    """Win32 `RECT` structure."""

    _fields_ = [
        ("left", wintypes.LONG),
        ("top", wintypes.LONG),
        ("right", wintypes.LONG),
        ("bottom", wintypes.LONG),
    ]


class WinPoint(ctypes.Structure):
    """Win32 `POINT` structure."""

    _fields_ = [
        ("x", wintypes.LONG),
        ("y", wintypes.LONG),
    ]


@dataclass(frozen=True, slots=True)
class TopWindowInfo:
    """Snapshot of a visible top-level Win32 window."""

    hwnd: int
    class_name: str
    title: str
    rect: tuple[int, int, int, int]
    is_foreground: bool


_WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
_PROTOTYPES_CONFIGURED = False


def _get_typed_user32_and_kernel32():
    """Configure explicit 64-bit `wintypes` signatures on `user32` and `kernel32` once."""
    global _PROTOTYPES_CONFIGURED
    if sys.platform != "win32":
        return None, None

    windll = getattr(ctypes, "windll", None)
    if windll is None:
        return None, None

    user32 = windll.user32
    kernel32 = windll.kernel32

    if not _PROTOTYPES_CONFIGURED:
        lresult = ctypes.c_ssize_t
        user32.GetForegroundWindow.argtypes = []
        user32.GetForegroundWindow.restype = wintypes.HWND

        user32.IsWindow.argtypes = [wintypes.HWND]
        user32.IsWindow.restype = wintypes.BOOL

        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        user32.IsWindowVisible.restype = wintypes.BOOL

        user32.IsIconic.argtypes = [wintypes.HWND]
        user32.IsIconic.restype = wintypes.BOOL

        user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.ShowWindow.restype = wintypes.BOOL

        user32.SetForegroundWindow.argtypes = [wintypes.HWND]
        user32.SetForegroundWindow.restype = wintypes.BOOL

        user32.BringWindowToTop.argtypes = [wintypes.HWND]
        user32.BringWindowToTop.restype = wintypes.BOOL

        user32.SetWindowPos.argtypes = [
            wintypes.HWND,
            wintypes.HWND,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.UINT,
        ]
        user32.SetWindowPos.restype = wintypes.BOOL

        user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetClassNameW.restype = ctypes.c_int

        user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetWindowTextW.restype = ctypes.c_int

        user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(WinRect)]
        user32.GetWindowRect.restype = wintypes.BOOL

        user32.EnumWindows.argtypes = [_WNDENUMPROC, wintypes.LPARAM]
        user32.EnumWindows.restype = wintypes.BOOL

        user32.EnumChildWindows.argtypes = [wintypes.HWND, _WNDENUMPROC, wintypes.LPARAM]
        user32.EnumChildWindows.restype = wintypes.BOOL

        user32.GetWindowThreadProcessId.argtypes = [
            wintypes.HWND,
            ctypes.POINTER(wintypes.DWORD),
        ]
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD

        user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
        user32.AttachThreadInput.restype = wintypes.BOOL

        user32.SendMessageW.argtypes = [
            wintypes.HWND,
            wintypes.UINT,
            wintypes.WPARAM,
            ctypes.c_void_p,
        ]
        user32.SendMessageW.restype = lresult

        user32.PostMessageW.argtypes = [
            wintypes.HWND,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
        ]
        user32.PostMessageW.restype = wintypes.BOOL

        user32.WindowFromPoint.argtypes = [WinPoint]
        user32.WindowFromPoint.restype = wintypes.HWND

        user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        user32.GetAncestor.restype = wintypes.HWND

        user32.keybd_event.argtypes = [
            wintypes.BYTE,
            wintypes.BYTE,
            wintypes.DWORD,
            ctypes.c_ulonglong,
        ]
        user32.keybd_event.restype = None

        kernel32.GetCurrentThreadId.argtypes = []
        kernel32.GetCurrentThreadId.restype = wintypes.DWORD

        _PROTOTYPES_CONFIGURED = True

    return user32, kernel32


def get_foreground_hwnd() -> int | None:
    """Return active foreground top-level HWND as an unsigned integer, or None."""
    user32, _ = _get_typed_user32_and_kernel32()
    if user32 is None:
        return None
    try:
        hwnd = user32.GetForegroundWindow()
        return int(hwnd) if hwnd else None
    except OSError:
        return None


def get_window_class(hwnd: int | None) -> str:
    """Return Win32 class name for `hwnd`, or empty string."""
    user32, _ = _get_typed_user32_and_kernel32()
    if user32 is None or not hwnd:
        return ""
    buf = ctypes.create_unicode_buffer(256)
    if user32.GetClassNameW(wintypes.HWND(hwnd), buf, 256) <= 0:
        return ""
    return buf.value


def get_window_rect(hwnd: int | None) -> tuple[int, int, int, int] | None:
    """Return `(left, top, right, bottom)` physical screen bounds for `hwnd`."""
    user32, _ = _get_typed_user32_and_kernel32()
    if user32 is None or not hwnd:
        return None
    rect = WinRect()
    if not user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rect)):
        return None
    return (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))


def get_root_window_at_point(screen_x: int, screen_y: int) -> int | None:
    """Return the root top-level HWND located at physical screen coordinates `(screen_x, screen_y)`."""
    user32, _ = _get_typed_user32_and_kernel32()
    if user32 is None:
        return None
    hit = user32.WindowFromPoint(WinPoint(screen_x, screen_y))
    if not hit:
        return None
    root = user32.GetAncestor(hit, _GA_ROOT)
    return int(root) if root else int(hit)


def bring_window_to_foreground(hwnd: int | None) -> bool:
    """Reliably bring `hwnd` to the foreground on Windows 10/11 without menu-bar side effects."""
    user32, kernel32 = _get_typed_user32_and_kernel32()
    if user32 is None or kernel32 is None or not hwnd:
        return False

    target = wintypes.HWND(hwnd)
    try:
        if not user32.IsWindow(target) or not user32.IsWindowVisible(target):
            return False
        if user32.IsIconic(target):
            user32.ShowWindow(target, _SW_RESTORE)
        else:
            user32.ShowWindow(target, _SW_SHOW)

        cur_fg = user32.GetForegroundWindow()
        if cur_fg and int(cur_fg) == int(hwnd):
            return True

        # Unassigned VK 0xFF unlocks Win32 foreground lock with zero application side effects.
        user32.keybd_event(0xFF, 0, 0, 0)
        user32.keybd_event(0xFF, 0, 0x0002, 0)

        fg_tid = int(user32.GetWindowThreadProcessId(cur_fg, None)) if cur_fg else 0
        cur_tid = int(kernel32.GetCurrentThreadId())
        attached = (
            bool(user32.AttachThreadInput(cur_tid, fg_tid, True))
            if (fg_tid and fg_tid != cur_tid)
            else False
        )
        try:
            swp_flags = _SWP_NOSIZE | _SWP_NOMOVE | _SWP_SHOWWINDOW
            user32.SetWindowPos(target, _HWND_TOPMOST, 0, 0, 0, 0, swp_flags)
            user32.SetWindowPos(target, _HWND_NOTOPMOST, 0, 0, 0, 0, swp_flags)
            user32.SetForegroundWindow(target)
            user32.BringWindowToTop(target)
        finally:
            if attached:
                user32.AttachThreadInput(cur_tid, fg_tid, False)

        final_fg = user32.GetForegroundWindow()
        return bool(final_fg and int(final_fg) == int(hwnd))
    except OSError:
        return False


def list_visible_windows_by_class(
    class_names: tuple[str, ...],
    *,
    exclude_hwnds: set[int] | None = None,
    min_size: int = 100,
) -> list[TopWindowInfo]:
    """Enumerate visible top-level windows matching `class_names` (64-bit HWND safe)."""
    user32, _ = _get_typed_user32_and_kernel32()
    if user32 is None or not class_names:
        return []

    excluded = exclude_hwnds or set()
    fg_raw = user32.GetForegroundWindow()
    fg_hwnd = int(fg_raw) if fg_raw else 0
    results: list[TopWindowInfo] = []

    def _cb(hwnd_ptr: int | None, _lparam: int) -> bool:
        if not hwnd_ptr:
            return True
        hwnd_int = int(hwnd_ptr)
        if hwnd_int in excluded:
            return True
        h = wintypes.HWND(hwnd_int)
        if not user32.IsWindowVisible(h):
            return True
        cls_buf = ctypes.create_unicode_buffer(256)
        if user32.GetClassNameW(h, cls_buf, 256) <= 0 or cls_buf.value not in class_names:
            return True
        rect = WinRect()
        if not user32.GetWindowRect(h, ctypes.byref(rect)):
            return True
        if (rect.right - rect.left) <= min_size or (rect.bottom - rect.top) <= min_size:
            return True
        title_buf = ctypes.create_unicode_buffer(512)
        user32.GetWindowTextW(h, title_buf, 512)
        results.append(
            TopWindowInfo(
                hwnd=hwnd_int,
                class_name=cls_buf.value,
                title=title_buf.value,
                rect=(int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)),
                is_foreground=(hwnd_int == fg_hwnd),
            )
        )
        return True

    proc = _WNDENUMPROC(_cb)
    user32.EnumWindows(proc, 0)
    return results


def read_child_edit_texts(
    parent_hwnd: int,
    *,
    edit_classes: tuple[str, ...] = ("RichEditD2DPT", "Edit"),
) -> tuple[str, ...]:
    """Read text buffers from child edit controls of `parent_hwnd` via `WM_GETTEXT`."""
    user32, _ = _get_typed_user32_and_kernel32()
    if user32 is None or not parent_hwnd:
        return ()

    texts: list[str] = []

    def _child_cb(child_ptr: int | None, _lparam: int) -> bool:
        if not child_ptr:
            return True
        ch = wintypes.HWND(int(child_ptr))
        cls_buf = ctypes.create_unicode_buffer(256)
        if user32.GetClassNameW(ch, cls_buf, 256) <= 0 or cls_buf.value not in edit_classes:
            return True
        length = int(user32.SendMessageW(ch, _WM_GETTEXTLENGTH, 0, 0))
        txt_buf = ctypes.create_unicode_buffer(max(length, 0) + 2)
        if length > 0:
            user32.SendMessageW(ch, _WM_GETTEXT, length + 1, ctypes.cast(txt_buf, ctypes.c_void_p))
        texts.append(txt_buf.value)
        return True

    proc = _WNDENUMPROC(_child_cb)
    user32.EnumChildWindows(wintypes.HWND(parent_hwnd), proc, 0)
    return tuple(texts)


def post_close_window(hwnd: int) -> None:
    """Post `WM_CLOSE` asynchronously to `hwnd`."""
    user32, _ = _get_typed_user32_and_kernel32()
    if user32 is None or not hwnd:
        return
    user32.PostMessageW(wintypes.HWND(hwnd), _WM_CLOSE, 0, 0)
