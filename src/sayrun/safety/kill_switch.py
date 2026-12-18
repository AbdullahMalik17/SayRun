"""Global kill switch backed by a dedicated pynput hotkey listener thread."""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable
from typing import Any, Self

from pynput import keyboard

DEFAULT_KILL_HOTKEY = "<ctrl>+<alt>+x"


class KillSwitchTriggeredError(RuntimeError):
    """Raised when an operation is aborted because the global kill switch fired."""


class KillSwitch:
    """Thread- and asyncio-safe global emergency stop bound to a system hotkey.

    Runs a dedicated daemon `pynput.keyboard.GlobalHotKeys` listener thread bound to
    `hotkey` (default: `Ctrl+Alt+X`). Triggering the hotkey (or calling `trigger()`)
    immediately sets the shared `threading.Event` and, if attached, schedules the
    shared `asyncio.Event` on its event loop via `call_soon_threadsafe`.
    """

    def __init__(
        self,
        hotkey: str = DEFAULT_KILL_HOTKEY,
        *,
        stop_event: threading.Event | None = None,
        async_event: asyncio.Event | None = None,
        loop: asyncio.AbstractEventLoop | None = None,
        on_trigger: Callable[[str], None] | None = None,
        listener_factory: Callable[[dict[str, Callable[[], None]]], Any] | None = None,
    ) -> None:
        self.hotkey = hotkey
        self.stop_event: threading.Event = stop_event if stop_event is not None else threading.Event()
        self._async_event: asyncio.Event | None = async_event
        self._loop: asyncio.AbstractEventLoop | None = loop
        self._on_trigger = on_trigger
        self._listener_factory = listener_factory
        self._listener: Any | None = None
        self._lock = threading.Lock()
        self._triggered_at: float | None = None
        self._reason: str | None = None
        self._running = False

    def attach_async_event(
        self,
        async_event: asyncio.Event,
        loop: asyncio.AbstractEventLoop | None = None,
    ) -> None:
        """Bind an `asyncio.Event` so hotkey triggers wake async waiters immediately."""
        with self._lock:
            self._async_event = async_event
            if loop is not None:
                self._loop = loop
            else:
                try:
                    self._loop = asyncio.get_running_loop()
                except RuntimeError:
                    self._loop = None
            if self.stop_event.is_set():
                self._signal_async_event_locked()

    def _signal_async_event_locked(self) -> None:
        if self._async_event is None:
            return
        if self._loop is not None and self._loop.is_running():
            self._loop.call_soon_threadsafe(self._async_event.set)
        else:
            self._async_event.set()

    def trigger(self, reason: str | None = None) -> None:
        """Immediately trip the kill switch across sync and async consumers."""
        resolved_reason = reason or f"Global kill switch triggered ({self.hotkey})."
        callback: Callable[[str], None] | None = None
        with self._lock:
            if not self.stop_event.is_set():
                self._triggered_at = time.perf_counter()
                self._reason = resolved_reason
                self.stop_event.set()
                self._signal_async_event_locked()
                callback = self._on_trigger
        if callback is not None:
            try:
                callback(resolved_reason)
            except Exception:  # noqa: BLE001, S110 — callback must never block emergency stop
                pass

    def reset(self) -> None:
        """Clear the stop signal for a fresh run."""
        with self._lock:
            self.stop_event.clear()
            if self._async_event is not None:
                if self._loop is not None and self._loop.is_running():
                    self._loop.call_soon_threadsafe(self._async_event.clear)
                else:
                    self._async_event.clear()
            self._triggered_at = None
            self._reason = None

    @property
    def is_triggered(self) -> bool:
        """Return True once the kill switch has been tripped."""
        return self.stop_event.is_set()

    @property
    def triggered_at(self) -> float | None:
        """Monotonic `perf_counter()` timestamp recorded when the switch fired."""
        return self._triggered_at

    @property
    def reason(self) -> str | None:
        """Human-readable trigger reason if tripped."""
        return self._reason

    @property
    def is_running(self) -> bool:
        """Return True while the background hotkey listener thread is active."""
        return self._running

    def raise_if_triggered(self) -> None:
        """Raise `KillSwitchTriggeredError` if the kill switch has fired."""
        if self.stop_event.is_set():
            raise KillSwitchTriggeredError(
                self._reason or f"Global kill switch triggered ({self.hotkey})."
            )

    def wait_interruptible(self, timeout_s: float) -> bool:
        """Wait up to `timeout_s` seconds, returning True immediately if stopped."""
        if timeout_s <= 0:
            return self.stop_event.is_set()
        return self.stop_event.wait(timeout=timeout_s)

    def _on_hotkey_activated(self) -> None:
        self.trigger(f"Global kill switch hotkey pressed ({self.hotkey}).")

    def start(self) -> KillSwitch:
        """Start the dedicated background `pynput` GlobalHotKeys listener thread."""
        with self._lock:
            if self._running:
                return self
            hotkeys = {self.hotkey: self._on_hotkey_activated}
            if self._listener_factory is not None:
                listener = self._listener_factory(hotkeys)
            else:
                listener = keyboard.GlobalHotKeys(hotkeys)
                listener.daemon = True
            self._listener = listener
            listener.start()
            self._running = True
        return self

    def stop(self) -> None:
        """Stop the background hotkey listener thread cleanly."""
        with self._lock:
            listener = self._listener
            self._listener = None
            self._running = False
        if listener is not None:
            try:
                listener.stop()
            except Exception:  # noqa: BLE001, S110 — shutdown must stay resilient
                pass

    def __enter__(self) -> Self:
        return self.start()

    def __exit__(self, _exc_type: object, _exc: object, _tb: object) -> None:
        self.stop()
