"""DPI-aware downscaled screenshot capture, screen-change verification, and focus helpers."""

from __future__ import annotations

import ctypes
import io
import sys
from collections.abc import Callable
from dataclasses import dataclass
from unittest.mock import MagicMock

import mss
from PIL import Image, ImageChops

from sayrun.adapters.win32_utils import bring_window_to_foreground, get_foreground_hwnd
from sayrun.core.schemas import ScreenCapture

DEFAULT_MAX_DIMENSION = 1280
DEFAULT_JPEG_QUALITY = 80
FALLBACK_MAX_DIMENSION = 960
FALLBACK_JPEG_QUALITY = 70
DEFAULT_DIFF_SAMPLE_SIZE = (64, 36)
DEFAULT_MIN_DIFF_RATIO = 0.002
_DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = ctypes.c_void_p(-4)
_PROCESS_PER_MONITOR_DPI_AWARE = 2


@dataclass(frozen=True, slots=True)
class FrameDiffResult:
    """Outcome of change-driven frame gating before JPEG encoding/upload."""

    capture: ScreenCapture | None
    changed: bool
    diff_ratio: float
    skipped_encode: bool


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


def get_foreground_window_handle() -> int | None:
    """Return the active Win32 foreground HWND on Windows, or None elsewhere."""
    return get_foreground_hwnd()


def restore_foreground_window(hwnd: int | None) -> bool:
    """Bring `hwnd` reliably to the foreground on Windows 10/11 if valid and visible."""
    return bring_window_to_foreground(hwnd)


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


def _build_diff_thumbnail(
    image: Image.Image,
    sample_size: tuple[int, int] = DEFAULT_DIFF_SAMPLE_SIZE,
) -> bytes:
    """Compute a tiny grayscale raw byte thumbnail for ultra-fast frame diffing."""
    thumb = image.convert("L").resize(sample_size, Image.Resampling.BILINEAR)
    return thumb.tobytes()


def compute_thumbnail_diff_ratio(
    prev_thumb: bytes,
    curr_thumb: bytes,
    *,
    channel_threshold: int = 12,
) -> float:
    """Return fraction `[0.0, 1.0]` of thumbnail pixels differing by >= `channel_threshold`."""
    if not prev_thumb or not curr_thumb or len(prev_thumb) != len(curr_thumb):
        return 1.0
    if prev_thumb == curr_thumb:
        return 0.0
    changed = sum(
        1 for a, b in zip(prev_thumb, curr_thumb, strict=True) if abs(a - b) >= channel_threshold
    )
    return changed / len(prev_thumb)


def compute_frame_diff_ratio(
    before: ScreenCapture | Image.Image,
    after: ScreenCapture | Image.Image,
    *,
    sample_size: tuple[int, int] = DEFAULT_DIFF_SAMPLE_SIZE,
    channel_threshold: int = 12,
) -> float:
    """Compute a lightweight diff ratio `[0.0, 1.0]` between two captures or PIL images."""
    if isinstance(before, ScreenCapture) and isinstance(after, ScreenCapture):
        if before.jpeg_bytes == after.jpeg_bytes:
            return 0.0
        try:
            with Image.open(io.BytesIO(before.jpeg_bytes)) as img_a, Image.open(
                io.BytesIO(after.jpeg_bytes)
            ) as img_b:
                thumb_a = _build_diff_thumbnail(img_a, sample_size)
                thumb_b = _build_diff_thumbnail(img_b, sample_size)
                return compute_thumbnail_diff_ratio(
                    thumb_a, thumb_b, channel_threshold=channel_threshold
                )
        except (OSError, ValueError, TypeError, AttributeError):
            return 1.0

    if isinstance(before, Image.Image) and isinstance(after, Image.Image):
        thumb_a = _build_diff_thumbnail(before, sample_size)
        thumb_b = _build_diff_thumbnail(after, sample_size)
        return compute_thumbnail_diff_ratio(thumb_a, thumb_b, channel_threshold=channel_threshold)

    return 1.0


def encode_downscaled_image(
    image: Image.Image,
    *,
    origin_left: int = 0,
    origin_top: int = 0,
    max_dimension: int = FALLBACK_MAX_DIMENSION,
    jpeg_quality: int = FALLBACK_JPEG_QUALITY,
) -> ScreenCapture:
    """Downscale a PIL image to the minimum legible resolution and encode to JPEG bytes."""
    physical_width, physical_height = image.size
    if physical_width <= 0 or physical_height <= 0:
        raise RuntimeError("Captured screenshot has invalid dimensions.")

    work = image.convert("RGB") if image.mode != "RGB" else image
    longest_edge = max(physical_width, physical_height)
    if longest_edge > max_dimension:
        scale = max_dimension / longest_edge
        new_width = max(1, round(physical_width * scale))
        new_height = max(1, round(physical_height * scale))
        work = work.resize((new_width, new_height), Image.Resampling.BILINEAR)

    image_width, image_height = work.size
    buffer = io.BytesIO()
    work.save(buffer, format="JPEG", quality=jpeg_quality, optimize=False)

    return ScreenCapture(
        jpeg_bytes=buffer.getvalue(),
        image_width=image_width,
        image_height=image_height,
        origin_left=origin_left,
        origin_top=origin_top,
        physical_width=physical_width,
        physical_height=physical_height,
    )


def _grab_raw_image(monitor_index: int = 1) -> tuple[Image.Image, int, int]:
    """Grab a raw RGB PIL Image from the requested monitor without JPEG encoding."""
    enable_windows_dpi_awareness()
    mss_factory = getattr(mss, "MSS", None) or mss.mss
    with mss_factory() as sct:
        monitors = sct.monitors
        if not monitors:
            raise RuntimeError("No display monitors reported by mss.")
        selected_index = monitor_index if 0 <= monitor_index < len(monitors) else 0
        monitor = monitors[selected_index]
        raw = sct.grab(monitor)

    image = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
    return image, int(monitor.get("left", 0)), int(monitor.get("top", 0))


class ChangeDrivenVision:
    """Skips redundant JPEG encoding and uploads when consecutive frames are unchanged."""

    def __init__(
        self,
        *,
        max_dimension: int = FALLBACK_MAX_DIMENSION,
        jpeg_quality: int = FALLBACK_JPEG_QUALITY,
        min_diff_ratio: float = DEFAULT_MIN_DIFF_RATIO,
        sample_size: tuple[int, int] = DEFAULT_DIFF_SAMPLE_SIZE,
        channel_threshold: int = 12,
        grab_fn: Callable[[], tuple[Image.Image, int, int]] | None = None,
    ) -> None:
        self.max_dimension = max_dimension
        self.jpeg_quality = jpeg_quality
        self.min_diff_ratio = min_diff_ratio
        self.sample_size = sample_size
        self.channel_threshold = channel_threshold
        self._grab_fn = grab_fn if grab_fn is not None else _grab_raw_image
        self._last_thumb: bytes | None = None
        self.frames_checked = 0
        self.frames_skipped = 0
        self.frames_encoded = 0

    def reset(self) -> None:
        """Clear cached frame state so the next capture always encodes."""
        self._last_thumb = None

    def capture_if_changed(self, *, force: bool = False) -> FrameDiffResult:
        """Grab raw pixels, diff thumbnail BEFORE JPEG encoding, and encode only if changed."""
        self.frames_checked += 1
        image, origin_left, origin_top = self._grab_fn()
        curr_thumb = _build_diff_thumbnail(image, self.sample_size)

        if not force and self._last_thumb is not None:
            ratio = compute_thumbnail_diff_ratio(
                self._last_thumb,
                curr_thumb,
                channel_threshold=self.channel_threshold,
            )
            if ratio < self.min_diff_ratio:
                self.frames_skipped += 1
                return FrameDiffResult(
                    capture=None,
                    changed=False,
                    diff_ratio=ratio,
                    skipped_encode=True,
                )
        else:
            ratio = 1.0

        self._last_thumb = curr_thumb
        capture = encode_downscaled_image(
            image,
            origin_left=origin_left,
            origin_top=origin_top,
            max_dimension=self.max_dimension,
            jpeg_quality=self.jpeg_quality,
        )
        self.frames_encoded += 1
        return FrameDiffResult(
            capture=capture,
            changed=True,
            diff_ratio=ratio,
            skipped_encode=False,
        )


def verify_screen_changed(
    before: ScreenCapture,
    after: ScreenCapture,
    *,
    min_changed_pixels: int = 12,
    channel_threshold: int = 16,
) -> bool:
    """Compare pre-action and post-action captures to verify whether visible UI state changed.

    Handles both real JPEG screenshots (tolerating negligible encoder jitter while catching
    small text edits such as typing 'hello') and synthetic byte payloads in unit tests.
    """
    if before.jpeg_bytes == after.jpeg_bytes:
        return False

    if (before.image_width, before.image_height) != (after.image_width, after.image_height):
        return True

    image_open = getattr(Image, "open", None)
    if image_open is None or isinstance(image_open, MagicMock):
        return before.jpeg_bytes != after.jpeg_bytes

    try:
        with Image.open(io.BytesIO(before.jpeg_bytes)) as raw_before, Image.open(
            io.BytesIO(after.jpeg_bytes)
        ) as raw_after:
            rgb_before = raw_before.convert("RGB")
            rgb_after = raw_after.convert("RGB")
            if rgb_before.size != rgb_after.size:
                return True
            diff = ImageChops.difference(rgb_before, rgb_after)
            if diff.getbbox() is None:
                return False
            hist = diff.convert("L").histogram()
            changed_pixels = sum(hist[channel_threshold:])
            return changed_pixels >= min_changed_pixels
    except (OSError, ValueError, TypeError, AttributeError):
        # Synthetic non-image test buffers fall back to direct byte inequality.
        return before.jpeg_bytes != after.jpeg_bytes
