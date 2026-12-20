"""Event-driven wait helpers replacing fixed `time.sleep()` delays (Stage 5).

Every wait checks the condition immediately (0 ms fast-path when already satisfied),
uses short event-interruptible intervals with strict timeouts, and exits immediately
when `stop_event` is set.
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable, Iterable
from typing import TypeVar

T = TypeVar("T")

DEFAULT_POLL_INTERVAL_S = 0.01


def wait_until(
    predicate: Callable[[], bool],
    *,
    timeout_s: float,
    poll_interval_s: float = DEFAULT_POLL_INTERVAL_S,
    stop_event: threading.Event | None = None,
) -> tuple[bool, float]:
    """Wait until `predicate()` returns True, `timeout_s` expires, or `stop_event` fires.

    Returns `(condition_met, elapsed_ms)`.
    """
    started_at = time.perf_counter()
    if predicate():
        return True, (time.perf_counter() - started_at) * 1000.0

    if timeout_s <= 0:
        return False, (time.perf_counter() - started_at) * 1000.0

    deadline = started_at + timeout_s
    interval = max(0.001, poll_interval_s)

    while True:
        if stop_event is not None and stop_event.is_set():
            return False, (time.perf_counter() - started_at) * 1000.0

        remaining = deadline - time.perf_counter()
        if remaining <= 0:
            return False, (time.perf_counter() - started_at) * 1000.0

        sleep_for = min(interval, remaining)
        if stop_event is not None:
            if stop_event.wait(timeout=sleep_for):
                return False, (time.perf_counter() - started_at) * 1000.0
        else:
            time.sleep(sleep_for)

        if predicate():
            return True, (time.perf_counter() - started_at) * 1000.0


async def async_wait_until(
    predicate: Callable[[], bool],
    *,
    timeout_s: float,
    poll_interval_s: float = DEFAULT_POLL_INTERVAL_S,
    stop_event: threading.Event | None = None,
) -> tuple[bool, float]:
    """Async counterpart to `wait_until` that yields cleanly to the `asyncio` event loop."""
    started_at = time.perf_counter()
    if predicate():
        return True, (time.perf_counter() - started_at) * 1000.0

    if timeout_s <= 0:
        return False, (time.perf_counter() - started_at) * 1000.0

    deadline = started_at + timeout_s
    interval = max(0.001, poll_interval_s)

    while True:
        if stop_event is not None and stop_event.is_set():
            return False, (time.perf_counter() - started_at) * 1000.0

        remaining = deadline - time.perf_counter()
        if remaining <= 0:
            return False, (time.perf_counter() - started_at) * 1000.0

        await asyncio.sleep(min(interval, remaining))

        if predicate():
            return True, (time.perf_counter() - started_at) * 1000.0


def wait_for_window_created(
    list_windows_fn: Callable[[], Iterable[int]],
    existing_hwnds: set[int],
    *,
    timeout_s: float = 4.0,
    poll_interval_s: float = 0.015,
    stop_event: threading.Event | None = None,
) -> int | None:
    """Wait until a new window HWND appears (or any window if `existing_hwnds` is empty)."""
    found: list[int] = []

    def _check() -> bool:
        current = set(list_windows_fn())
        new_hwnds = current - existing_hwnds
        if new_hwnds:
            found.append(next(iter(new_hwnds)))
            return True
        if current and not existing_hwnds:
            found.append(next(iter(current)))
            return True
        return False

    met, _ = wait_until(
        _check,
        timeout_s=timeout_s,
        poll_interval_s=poll_interval_s,
        stop_event=stop_event,
    )
    return found[0] if met and found else None


def wait_for_focus_change(
    get_foreground_fn: Callable[[], int | None],
    target_hwnd: int,
    *,
    timeout_s: float = 0.25,
    poll_interval_s: float = 0.008,
    stop_event: threading.Event | None = None,
) -> bool:
    """Wait until `get_foreground_fn()` reports `target_hwnd` (returns immediately if already active)."""
    met, _ = wait_until(
        lambda: get_foreground_fn() == target_hwnd,
        timeout_s=timeout_s,
        poll_interval_s=poll_interval_s,
        stop_event=stop_event,
    )
    return met


def wait_for_uia_element(
    find_element_fn: Callable[[], T | None],
    *,
    timeout_s: float = 2.0,
    poll_interval_s: float = 0.015,
    stop_event: threading.Event | None = None,
) -> T | None:
    """Wait until `find_element_fn()` returns a non-None element reference or times out."""
    result: list[T] = []

    def _check() -> bool:
        item = find_element_fn()
        if item is not None:
            result.append(item)
            return True
        return False

    met, _ = wait_until(
        _check,
        timeout_s=timeout_s,
        poll_interval_s=poll_interval_s,
        stop_event=stop_event,
    )
    return result[0] if met and result else None
