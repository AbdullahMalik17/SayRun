"""Concurrent `asyncio` pipeline for low-latency voice/UI/reasoning/execution (Stage 5).

Runs audio streaming, UIA-first observation, reasoning/routing, and action execution
concurrently inside one `asyncio` event loop. Only harmless, reversible prep steps
(such as pre-reading the UIA tree or checking frame diffs) may overlap with reasoning;
every executable action remains strictly serialized behind Stage 3 policy, confirmation,
`IsPassword` blocking, and the global kill switch.
"""

from __future__ import annotations

import asyncio
import inspect
import threading
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sayrun.adapters.executor import ApprovedExecutionToken, execute_approved_action
from sayrun.adapters.screenshot import ChangeDrivenVision
from sayrun.adapters.uia import (
    UIAFirstObserver,
    UITreeSnapshot,
    read_active_window_uia_tree,
)
from sayrun.core.fast_path import execute_fast_path, route_local_fast_path
from sayrun.core.schemas import ProposedAction, ScreenCapture
from sayrun.observability.action_logger import (
    DEFAULT_LOG_PATH,
    append_action_log,
    append_security_event,
)
from sayrun.safety.kill_switch import KillSwitch, KillSwitchTriggeredError
from sayrun.safety.password_guard import (
    FocusedElementInfo,
    PasswordFieldBlockedError,
    check_focused_element_for_password,
    get_focused_uia_element,
)
from sayrun.safety.policy import evaluate_policy


@dataclass(frozen=True, slots=True)
class PipelineResult:
    """Aggregate result and latency metrics from a `ConcurrentPipeline.run_command` call."""

    run_id: str
    status: str
    ttfa_ms: float | None
    tpa_ms: float | None
    total_latency_ms: float
    executed_steps: int
    step_latencies_ms: tuple[float, ...]
    fast_path_used: bool
    matched_rule: str | None
    uia_hits: int
    screenshot_fallbacks: int
    vision_frames_skipped: int
    prep_steps_run: int
    audio_chunks_drained: int
    error: str | None = None


class ConcurrentPipeline:
    """Runs audio ingest, UIA observation, routing/reasoning, and gated execution concurrently."""

    def __init__(
        self,
        *,
        observer: UIAFirstObserver | None = None,
        vision: ChangeDrivenVision | None = None,
        kill_switch: KillSwitch | None = None,
        stop_event: threading.Event | None = None,
        focus_inspector_fn: Callable[[], FocusedElementInfo | None] | None = None,
        execute_fn: Callable[..., None] = execute_approved_action,
        confirm_fn: Callable[[ProposedAction], bool] | None = None,
        propose_fn: Callable[[str, UITreeSnapshot, ScreenCapture | None], Awaitable[ProposedAction] | ProposedAction] | None = None,
        prep_fn: Callable[[str], Any] | None = None,
        log_path: Path | str = DEFAULT_LOG_PATH,
    ) -> None:
        self.observer = observer or UIAFirstObserver(tree_reader_fn=read_active_window_uia_tree)
        self.vision = vision
        self.kill_switch = kill_switch
        self.stop_event = (
            stop_event
            if stop_event is not None
            else (kill_switch.stop_event if kill_switch is not None else threading.Event())
        )
        self.focus_inspector_fn = focus_inspector_fn
        self.execute_fn = execute_fn
        self.confirm_fn = confirm_fn
        self.propose_fn = propose_fn
        self.prep_fn = prep_fn
        self.log_path = log_path

    def _is_stopped(self) -> bool:
        return self.stop_event.is_set()

    async def _drain_audio_queue(
        self,
        audio_queue: asyncio.Queue[bytes] | None,
        done_event: asyncio.Event,
    ) -> int:
        """Continuously drain incoming audio chunks concurrently without blocking execution."""
        if audio_queue is None:
            return 0
        drained = 0
        while not done_event.is_set() and not self._is_stopped():
            try:
                _ = audio_queue.get_nowait()
                drained += 1
            except asyncio.QueueEmpty:
                await asyncio.sleep(0.005)
        while not audio_queue.empty():
            try:
                audio_queue.get_nowait()
                drained += 1
            except asyncio.QueueEmpty:
                break
        return drained

    async def _run_reversible_prep(self, command: str) -> int:
        """Run harmless, reversible preparation concurrently (never mutates target apps)."""
        if self.prep_fn is None or self._is_stopped():
            return 0
        if inspect.iscoroutinefunction(self.prep_fn):
            await self.prep_fn(command)
        else:
            await asyncio.to_thread(self.prep_fn, command)
        return 1

    async def run_command(
        self,
        command: str,
        *,
        token: ApprovedExecutionToken,
        audio_queue: asyncio.Queue[bytes] | None = None,
        run_id: str | None = None,
    ) -> PipelineResult:
        """Execute a command using concurrent observation, prep, audio ingest, and fast-path routing."""
        started_at = time.perf_counter()
        resolved_run_id = run_id or uuid.uuid4().hex
        done_event = asyncio.Event()
        start_uia_hits = self.observer.uia_hits
        start_fallbacks = self.observer.screenshot_fallbacks
        start_skipped = self.vision.frames_skipped if self.vision is not None else 0

        if self._is_stopped():
            return PipelineResult(
                run_id=resolved_run_id,
                status="aborted_by_kill_switch",
                ttfa_ms=None,
                tpa_ms=None,
                total_latency_ms=(time.perf_counter() - started_at) * 1000.0,
                executed_steps=0,
                step_latencies_ms=(),
                fast_path_used=False,
                matched_rule=None,
                uia_hits=0,
                screenshot_fallbacks=0,
                vision_frames_skipped=0,
                prep_steps_run=0,
                audio_chunks_drained=0,
                error="Global kill switch active.",
            )

        audio_task = asyncio.create_task(self._drain_audio_queue(audio_queue, done_event))
        observe_task = asyncio.create_task(asyncio.to_thread(self.observer.observe))
        prep_task = asyncio.create_task(self._run_reversible_prep(command))

        try:
            # Route local fast-path concurrently while UIA observation & reversible prep run.
            inspector = (
                self.focus_inspector_fn
                if self.focus_inspector_fn is not None
                else (get_focused_uia_element if self.execute_fn is execute_approved_action else None)
            )
            try:
                fast_plan = route_local_fast_path(
                    command,
                    focused_element_fn=inspector if command.strip().lower().startswith("type ") else None,
                )
            except PasswordFieldBlockedError as exc:
                done_event.set()
                audio_chunks, _, prep_steps = await asyncio.gather(
                    audio_task, observe_task, prep_task, return_exceptions=False
                )
                append_security_event(
                    event_type="password_field_blocked",
                    reason=str(exc),
                    action="type",
                    target_label="Focused input",
                    log_path=self.log_path,
                )
                return PipelineResult(
                    run_id=resolved_run_id,
                    status="blocked_by_policy",
                    ttfa_ms=None,
                    tpa_ms=None,
                    total_latency_ms=(time.perf_counter() - started_at) * 1000.0,
                    executed_steps=0,
                    step_latencies_ms=(),
                    fast_path_used=True,
                    matched_rule="type_focused",
                    uia_hits=self.observer.uia_hits - start_uia_hits,
                    screenshot_fallbacks=self.observer.screenshot_fallbacks - start_fallbacks,
                    vision_frames_skipped=(
                        self.vision.frames_skipped - start_skipped if self.vision is not None else 0
                    ),
                    prep_steps_run=prep_steps,
                    audio_chunks_drained=audio_chunks,
                    error=str(exc),
                )

            if fast_plan is not None:
                # Start execution immediately — reversible UIA prep finishes concurrently.
                fp_result = await asyncio.to_thread(
                    execute_fast_path,
                    fast_plan,
                    token=token,
                    confirm_fn=self.confirm_fn,
                    execute_fn=self.execute_fn,
                    focus_inspector_fn=inspector,
                    stop_event=self.stop_event,
                    log_path=self.log_path,
                    run_id=resolved_run_id,
                )
                done_event.set()
                audio_chunks, _, prep_steps = await asyncio.gather(
                    audio_task, observe_task, prep_task, return_exceptions=False
                )
                total_ms = (time.perf_counter() - started_at) * 1000.0
                return PipelineResult(
                    run_id=resolved_run_id,
                    status=fp_result.status,
                    ttfa_ms=fp_result.ttfa_ms,
                    tpa_ms=fp_result.tpa_ms,
                    total_latency_ms=total_ms,
                    executed_steps=fp_result.executed_steps,
                    step_latencies_ms=fp_result.step_latencies_ms,
                    fast_path_used=True,
                    matched_rule=fp_result.matched_rule,
                    uia_hits=self.observer.uia_hits - start_uia_hits,
                    screenshot_fallbacks=self.observer.screenshot_fallbacks - start_fallbacks,
                    vision_frames_skipped=(
                        self.vision.frames_skipped - start_skipped if self.vision is not None else 0
                    ),
                    prep_steps_run=prep_steps,
                    audio_chunks_drained=audio_chunks,
                    error=fp_result.error,
                )

            # Model fallback path: await concurrent UIA observation & optional change-driven screenshot.
            perception, prep_steps = await asyncio.gather(observe_task, prep_task)
            screenshot = perception.screenshot
            if screenshot is None and perception.used_screenshot_fallback and self.vision is not None:
                diff_res = await asyncio.to_thread(self.vision.capture_if_changed)
                screenshot = diff_res.capture

            if self._is_stopped():
                done_event.set()
                audio_chunks = await audio_task
                return PipelineResult(
                    run_id=resolved_run_id,
                    status="aborted_by_kill_switch",
                    ttfa_ms=None,
                    tpa_ms=None,
                    total_latency_ms=(time.perf_counter() - started_at) * 1000.0,
                    executed_steps=0,
                    step_latencies_ms=(),
                    fast_path_used=False,
                    matched_rule=None,
                    uia_hits=self.observer.uia_hits - start_uia_hits,
                    screenshot_fallbacks=self.observer.screenshot_fallbacks - start_fallbacks,
                    vision_frames_skipped=(
                        self.vision.frames_skipped - start_skipped if self.vision is not None else 0
                    ),
                    prep_steps_run=prep_steps,
                    audio_chunks_drained=audio_chunks,
                    error="Global kill switch active.",
                )

            if self.propose_fn is None:
                done_event.set()
                audio_chunks = await audio_task
                return PipelineResult(
                    run_id=resolved_run_id,
                    status="proposal_failed",
                    ttfa_ms=None,
                    tpa_ms=None,
                    total_latency_ms=(time.perf_counter() - started_at) * 1000.0,
                    executed_steps=0,
                    step_latencies_ms=(),
                    fast_path_used=False,
                    matched_rule=None,
                    uia_hits=self.observer.uia_hits - start_uia_hits,
                    screenshot_fallbacks=self.observer.screenshot_fallbacks - start_fallbacks,
                    vision_frames_skipped=(
                        self.vision.frames_skipped - start_skipped if self.vision is not None else 0
                    ),
                    prep_steps_run=prep_steps,
                    audio_chunks_drained=audio_chunks,
                    error="No model proposal handler configured for non-fast-path command.",
                )

            raw_proposal = self.propose_fn(command, perception.tree, screenshot)
            proposal = await raw_proposal if asyncio.iscoroutine(raw_proposal) else raw_proposal

            decision = evaluate_policy(proposal)
            if not decision.allowed:
                done_event.set()
                audio_chunks = await audio_task
                return PipelineResult(
                    run_id=resolved_run_id,
                    status="blocked_by_policy",
                    ttfa_ms=None,
                    tpa_ms=None,
                    total_latency_ms=(time.perf_counter() - started_at) * 1000.0,
                    executed_steps=0,
                    step_latencies_ms=(),
                    fast_path_used=False,
                    matched_rule=None,
                    uia_hits=self.observer.uia_hits - start_uia_hits,
                    screenshot_fallbacks=self.observer.screenshot_fallbacks - start_fallbacks,
                    vision_frames_skipped=(
                        self.vision.frames_skipped - start_skipped if self.vision is not None else 0
                    ),
                    prep_steps_run=prep_steps,
                    audio_chunks_drained=audio_chunks,
                    error=decision.reason or "Blocked by local safety policy.",
                )

            if self.confirm_fn is not None and not bool(self.confirm_fn(proposal)):
                done_event.set()
                audio_chunks = await audio_task
                return PipelineResult(
                    run_id=resolved_run_id,
                    status="denied",
                    ttfa_ms=None,
                    tpa_ms=None,
                    total_latency_ms=(time.perf_counter() - started_at) * 1000.0,
                    executed_steps=0,
                    step_latencies_ms=(),
                    fast_path_used=False,
                    matched_rule=None,
                    uia_hits=self.observer.uia_hits - start_uia_hits,
                    screenshot_fallbacks=self.observer.screenshot_fallbacks - start_fallbacks,
                    vision_frames_skipped=(
                        self.vision.frames_skipped - start_skipped if self.vision is not None else 0
                    ),
                    prep_steps_run=prep_steps,
                    audio_chunks_drained=audio_chunks,
                    error="Denied by confirmation wall.",
                )

            step_started = time.perf_counter()
            if proposal.action == "type" and inspector is not None and self.execute_fn is not execute_approved_action:
                pw_check = check_focused_element_for_password(focus_inspector_fn=inspector)
                if pw_check.blocked:
                    raise PasswordFieldBlockedError(
                        pw_check.reason or "Hard-blocked: focused UI element is a password or secret field."
                    )

            if self.execute_fn is execute_approved_action:
                await asyncio.to_thread(
                    self.execute_fn,
                    proposal,
                    token=token,
                    screenshot=screenshot,
                    element_ref=perception.target_element,
                    stop_event=self.stop_event,
                    focus_inspector_fn=inspector,
                    security_log_path=self.log_path,
                )
            else:
                await asyncio.to_thread(self.execute_fn, proposal, token=token)

            step_ms = (time.perf_counter() - step_started) * 1000.0
            total_ms = (time.perf_counter() - started_at) * 1000.0
            ttfa_ms = total_ms
            append_action_log(
                proposed_action=proposal,
                approved=True,
                execution_status="executed",
                command_to_proposal_ms=0.0,
                log_path=self.log_path,
                run_id=resolved_run_id,
                step_index=0,
                ttfa_ms=ttfa_ms,
                step_latency_ms=step_ms,
                final_status="completed",
            )
            done_event.set()
            audio_chunks = await audio_task
            return PipelineResult(
                run_id=resolved_run_id,
                status="completed",
                ttfa_ms=ttfa_ms,
                tpa_ms=step_ms,
                total_latency_ms=total_ms,
                executed_steps=1,
                step_latencies_ms=(step_ms,),
                fast_path_used=False,
                matched_rule=None,
                uia_hits=self.observer.uia_hits - start_uia_hits,
                screenshot_fallbacks=self.observer.screenshot_fallbacks - start_fallbacks,
                vision_frames_skipped=(
                    self.vision.frames_skipped - start_skipped if self.vision is not None else 0
                ),
                prep_steps_run=prep_steps,
                audio_chunks_drained=audio_chunks,
            )
        except (KillSwitchTriggeredError, asyncio.CancelledError) as exc:
            done_event.set()
            for task in (audio_task, observe_task, prep_task):
                if not task.done():
                    task.cancel()
            return PipelineResult(
                run_id=resolved_run_id,
                status="aborted_by_kill_switch",
                ttfa_ms=None,
                tpa_ms=None,
                total_latency_ms=(time.perf_counter() - started_at) * 1000.0,
                executed_steps=0,
                step_latencies_ms=(),
                fast_path_used=False,
                matched_rule=None,
                uia_hits=self.observer.uia_hits - start_uia_hits,
                screenshot_fallbacks=self.observer.screenshot_fallbacks - start_fallbacks,
                vision_frames_skipped=(
                    self.vision.frames_skipped - start_skipped if self.vision is not None else 0
                ),
                prep_steps_run=0,
                audio_chunks_drained=0,
                error=str(exc) or "Cancelled.",
            )
        except PasswordFieldBlockedError as exc:
            done_event.set()
            audio_chunks = await audio_task
            return PipelineResult(
                run_id=resolved_run_id,
                status="blocked_by_policy",
                ttfa_ms=None,
                tpa_ms=None,
                total_latency_ms=(time.perf_counter() - started_at) * 1000.0,
                executed_steps=0,
                step_latencies_ms=(),
                fast_path_used=False,
                matched_rule=None,
                uia_hits=self.observer.uia_hits - start_uia_hits,
                screenshot_fallbacks=self.observer.screenshot_fallbacks - start_fallbacks,
                vision_frames_skipped=(
                    self.vision.frames_skipped - start_skipped if self.vision is not None else 0
                ),
                prep_steps_run=0,
                audio_chunks_drained=audio_chunks,
                error=str(exc),
            )
        finally:
            done_event.set()
            for task in (audio_task, observe_task, prep_task):
                if not task.done():
                    task.cancel()
