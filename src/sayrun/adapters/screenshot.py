"""DPI-aware, downscaled single-screenshot capture using mss and Pillow."""

from __future__ import annotations

import ctypes
import io
import sys

import mss
from PIL import Image

from sayrun.core.schemas import ScreenCapture

DEFAULT_MAX_DIMENSION = 1280
DEFAULT_JPEG_QUALITY = 80
_DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = ctypes.c_void_p(-4)
_PROCESS_PER_MONITOR_DPI_AWARE = 2


def enable_windows_dpi_awareness() -> bool:
    """Enable per-monitor DPI awareness on Windows 10/11 before screen/cursor calls.

    Returns True if DPI awareness was set or already active on Windows, False otherwise.
    """
    if sys.platform != "win32":
        return False

    windll = getattr(ctypes, "windll", None)
    if windll is None:
        return False

    try:
        set_context = windll.user32.SetProcessDpiAwarenessContext
        if set_context(_DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2):
            return True
    except (AttributeError, OSError):
        pass

    try:
        # E_ACCESSDENIED (0x80070005 / -2147024891) means DPI awareness was already set.
        hr = windll.shcore.SetProcessDpiAwareness(_PROCESS_PER_MONITOR_DPI_AWARE)
        if hr in (0, -2147024891):
            return True
    except (AttributeError, OSError):
        pass

    try:
        if windll.user32.SetProcessDPIAware():
            return True
    except (AttributeError, OSError):
        pass

    return False


def capture_downscaled_screenshot(
    *,
    monitor_index: int = 1,
    max_dimension: int = DEFAULT_MAX_DIMENSION,
    jpeg_quality: int = DEFAULT_JPEG_QUALITY,
) -> ScreenCapture:
    """Capture a single DPI-aware screenshot and downscale it in memory to JPEG bytes."""
    if max_dimension <= 0:
        raise ValueError("max_dimension must be positive.")
    if not (1 <= jpeg_quality <= 95):
        raise ValueError("jpeg_quality must be between 1 and 95.")

    enable_windows_dpi_awareness()

    mss_factory = getattr(mss, "MSS", None) or mss.mss
    with mss_factory() as sct:
        monitors = sct.monitors
        if not monitors:
            raise RuntimeError("No display monitors reported by mss.")
        selected_index = monitor_index if 0 <= monitor_index < len(monitors) else 0
        monitor = monitors[selected_index]
        raw = sct.grab(monitor)

    physical_width, physical_height = raw.size
    if physical_width <= 0 or physical_height <= 0:
        raise RuntimeError("Captured screenshot has invalid dimensions.")

    image = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")

    longest_edge = max(physical_width, physical_height)
    if longest_edge > max_dimension:
        scale = max_dimension / longest_edge
        new_width = max(1, round(physical_width * scale))
        new_height = max(1, round(physical_height * scale))
        image = image.resize((new_width, new_height), Image.Resampling.LANCZOS)

    image_width, image_height = image.size
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=jpeg_quality, optimize=True)

    return ScreenCapture(
        jpeg_bytes=buffer.getvalue(),
        image_width=image_width,
        image_height=image_height,
        origin_left=int(monitor.get("left", 0)),
        origin_top=int(monitor.get("top", 0)),
        physical_width=physical_width,
        physical_height=physical_height,
    )
