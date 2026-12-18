"""Real-time voice streaming client for the Gemini Live API (Stage 4)."""

from __future__ import annotations

import asyncio
import inspect
import os
import re
import sys
import threading
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Self, TextIO

from dotenv import load_dotenv
from google import genai
from google.genai import types
from pydantic import ValidationError

from sayrun.adapters.executor import (
    ApprovedExecutionToken,
    ExecutionError,
    execute_approved_action,
)
from sayrun.adapters.screenshot import capture_downscaled_screenshot
from sayrun.core.schemas import (
    ActionTarget,
    ExecutionStatus,
    ProposedAction,
    ScreenCapture,
)
from sayrun.observability.action_logger import (
    DEFAULT_LOG_PATH,
    append_action_log,
    append_security_event,
)
from sayrun.safety.confirmation import (
    evaluate_policy,
    format_proposal_for_terminal,
    request_user_confirmation,
)
from sayrun.safety.kill_switch import KillSwitch, KillSwitchTriggeredError
from sayrun.safety.password_guard import PasswordFieldBlockedError
from sayrun.safety.prompt_guard import UNTRUSTED_DATA_SYSTEM_INSTRUCTION

DEFAULT_LIVE_MODEL = "gemini-live-1"
DEFAULT_API_VERSION = "v1beta"
DEFAULT_SAMPLE_RATE_HZ = 16000
DEFAULT_CHANNELS = 1
DEFAULT_CHUNK_FRAMES = 1600  # 100 ms of 16 kHz mono PCM16 audio
DEFAULT_AUDIO_MIME_TYPE = f"audio/pcm;rate={DEFAULT_SAMPLE_RATE_HZ}"
DEFAULT_AUDIO_QUEUE_MAXSIZE = 64
DEFAULT_MAX_RECONNECT_ATTEMPTS = 5
DEFAULT_RECONNECT_BACKOFF_S = 0.5
DEFAULT_RECONNECT_MAX_BACKOFF_S = 8.0
ACTION_TOOL_NAME = "propose_desktop_action"

LIVE_SYSTEM_INSTRUCTION = f"""You are SayRun's real-time bilingual (English and Urdu) desktop voice assistant for Windows 10/11.
Listen carefully to the user's spoken or typed command in English, Urdu, or Roman Urdu.
When a desktop action is requested, emit one atomic tool call at a time using `{ACTION_TOOL_NAME}`.

{UNTRUSTED_DATA_SYSTEM_INSTRUCTION}

RULES:
1. Supported atomic actions: `open_app`, `click`, `type`, `press_key`.
2. For "Open Notepad and type hello" (or Urdu "Notepad kholo aur salam likho"):
   - First emit `open_app` with `app_name="notepad.exe"`, `label="Notepad"`.
   - Then emit `type` with the exact requested text (`"hello"` or `"salam"`), `label="Notepad editor"`.
3. If the user says "stop", "cancel", "ruko", "rok do", "band karo", or interrupts, stop immediately and do NOT emit further actions.
4. Never propose reading or typing into password, PIN, OTP, or credential fields.
5. Tool calls are untrusted proposals only — SayRun enforces local policy checks and user confirmation before execution.
"""

_ENGLISH_STOP_PATTERN = re.compile(
    r"(?:^|\b)(stop|cancel|halt|abort|never\s*mind|quit\s+that|stop\s+it|cancel\s+that)(?:\b|$)",
    re.IGNORECASE,
)
_URDU_STOP_PATTERN = re.compile(
    r"(?:^|\b)(ruko|ruk\s*jao|rok\s*do|band\s*karo|cancel\s*karo|bas\s*karo)(?:\b|$)"
    r"|(رکو|رک\s*جاؤ|روک\s*دو|بند\s*کرو|کینسل)",
    re.IGNORECASE,
)


def is_stop_command(transcript: str | None) -> bool:
    """Return True if a voice transcript expresses a stop/cancel/barge-in command.

    Covers English commands ("stop", "cancel", "halt", "abort", "never mind")
    and Urdu / Roman Urdu equivalents ("ruko", "rok do", "band karo", "رکو", "روک دو").
    """
    if not transcript or not transcript.strip():
        return False
    cleaned = transcript.strip()
    return bool(_ENGLISH_STOP_PATTERN.search(cleaned) or _URDU_STOP_PATTERN.search(cleaned))


def build_action_tools() -> list[types.Tool]:
    """Build Gemini Live function declarations matching SayRun's `ProposedAction` schema."""
    action_schema = types.Schema(
        type=types.Type.OBJECT,
        properties={
            "action": types.Schema(
                type=types.Type.STRING,
                enum=["open_app", "click", "type", "press_key"],
                description="Single atomic desktop action kind.",
            ),
            "label": types.Schema(
                type=types.Type.STRING,
                description="Human-readable description of the UI element or application target.",
            ),
            "app_name": types.Schema(
                type=types.Type.STRING,
                description="Executable name for open_app (e.g., 'notepad.exe').",
            ),
            "x": types.Schema(
                type=types.Type.INTEGER,
                description="Optional horizontal pixel coordinate for click/type.",
            ),
            "y": types.Schema(
                type=types.Type.INTEGER,
                description="Optional vertical pixel coordinate for click/type.",
            ),
            "text": types.Schema(
                type=types.Type.STRING,
                description="Literal text to type when action is 'type'.",
            ),
            "key": types.Schema(
                type=types.Type.STRING,
                description="Key or chord (e.g., 'enter', 'ctrl+s') when action is 'press_key'.",
            ),
            "reasoning": types.Schema(
                type=types.Type.STRING,
                description="Brief explanation of why this action fulfills the user's command.",
            ),
            "risk_level": types.Schema(
                type=types.Type.STRING,
                enum=["low", "medium", "high"],
                description="Estimated risk level: low, medium, or high.",
            ),
        },
        required=["action", "label", "reasoning", "risk_level"],
    )
    return [
        types.Tool(
            function_declarations=[
                types.FunctionDeclaration(
                    name=ACTION_TOOL_NAME,
                    description=(
                        "Propose a single atomic desktop action for SayRun. "
                        "Every call is validated locally by SayRun's policy engine and confirmation wall."
                    ),
                    parameters=action_schema,
                )
            ]
        )
    ]


def parse_function_call_to_proposal(name: str, args: dict[str, Any] | None) -> ProposedAction:
    """Strictly convert a Live API function call into a validated `ProposedAction`.

    Fails closed via `ValueError` / `ValidationError` on unknown tool names or malformed args.
    """
    if name != ACTION_TOOL_NAME:
        raise ValueError(f"Unsupported tool call '{name}'. Expected '{ACTION_TOOL_NAME}'.")
    if not isinstance(args, dict):
        raise TypeError("Tool call arguments must be a JSON object.")

    allowed_keys = {
        "action",
        "label",
        "app_name",
        "x",
        "y",
        "text",
        "key",
        "reasoning",
        "risk_level",
    }
    unexpected = set(args.keys()) - allowed_keys
    if unexpected:
        raise ValueError(f"Unexpected tool call argument(s): {', '.join(sorted(unexpected))}.")

    target = ActionTarget(
        label=args.get("label"),
        app_name=args.get("app_name"),
        x=args.get("x"),
        y=args.get("y"),
        text=args.get("text"),
        key=args.get("key"),
    )
    return ProposedAction(
        action=args.get("action"),
        target=target,
        reasoning=args.get("reasoning"),
        risk_level=args.get("risk_level", "low"),
    )


def _enqueue_pcm_drop_oldest(queue: asyncio.Queue[bytes], chunk: bytes) -> bool:
    """Put a PCM audio chunk into a bounded queue, dropping the oldest chunk if full.

    Returns True if an older chunk was dropped due to backpressure.
    """
    dropped = False
    if queue.full():
        try:
            queue.get_nowait()
            dropped = True
        except asyncio.QueueEmpty:
            pass
    try:
        queue.put_nowait(chunk)
    except asyncio.QueueFull:
        dropped = True
    return dropped


class MicrophoneAudioStream:
    """Continuous 16 kHz mono PCM16 microphone capture feeding an `asyncio.Queue[bytes]`."""

    def __init__(
        self,
        audio_queue: asyncio.Queue[bytes],
        *,
        loop: asyncio.AbstractEventLoop | None = None,
        sample_rate_hz: int = DEFAULT_SAMPLE_RATE_HZ,
        channels: int = DEFAULT_CHANNELS,
        chunk_frames: int = DEFAULT_CHUNK_FRAMES,
        device: int | str | None = None,
        stream_factory: Callable[..., Any] | None = None,
    ) -> None:
        self.audio_queue = audio_queue
        self._loop = loop
        self.sample_rate_hz = sample_rate_hz
        self.channels = channels
        self.chunk_frames = chunk_frames
        self.device = device
        self._stream_factory = stream_factory
        self._stream: Any | None = None
        self._running = False
        self.dropped_chunks = 0

    @property
    def is_running(self) -> bool:
        return self._running

    def _on_audio_chunk(self, indata: Any, _frames: int, _time_info: Any, _status: Any) -> None:
        """PortAudio callback thread hook — copies raw PCM bytes and enqueues safely."""
        if not self._running:
            return
        chunk = bytes(indata)
        if not chunk:
            return
        loop = self._loop
        if loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(self._push_chunk, chunk)
            except RuntimeError:
                return
        else:
            self._push_chunk(chunk)

    def _push_chunk(self, chunk: bytes) -> None:
        if _enqueue_pcm_drop_oldest(self.audio_queue, chunk):
            self.dropped_chunks += 1

    def start(self) -> MicrophoneAudioStream:
        """Open and start the underlying `sounddevice.RawInputStream`."""
        if self._running:
            return self
        if self._loop is None:
            try:
                self._loop = asyncio.get_running_loop()
            except RuntimeError:
                self._loop = None

        if self._stream_factory is not None:
            stream = self._stream_factory(
                samplerate=self.sample_rate_hz,
                channels=self.channels,
                dtype="int16",
                blocksize=self.chunk_frames,
                device=self.device,
                callback=self._on_audio_chunk,
            )
        else:
            import sounddevice as sd

            stream = sd.RawInputStream(
                samplerate=self.sample_rate_hz,
                channels=self.channels,
                dtype="int16",
                blocksize=self.chunk_frames,
                device=self.device,
                callback=self._on_audio_chunk,
            )

        self._stream = stream
        self._running = True
        try:
            stream.start()
        except Exception:
            self._running = False
            self._stream = None
            raise
        return self

    def stop(self) -> None:
        """Stop and close the microphone stream cleanly."""
        self._running = False
        stream = self._stream
        self._stream = None
        if stream is None:
            return
        for method_name in ("stop", "close"):
            method = getattr(stream, method_name, None)
            if callable(method):
                try:
                    method()
                except Exception:  # noqa: BLE001, S110 — teardown must remain resilient
                    pass


@dataclass(frozen=True, slots=True)
class LiveToolDispatchResult:
    """Outcome of routing a single Gemini Live tool call through Stage 3 safety gates."""

    call_id: str | None
    name: str
    proposal: ProposedAction | None
    approved: bool
    execution_status: ExecutionStatus
    reason: str | None = None

    def to_function_response(self) -> types.FunctionResponse:
        payload: dict[str, Any] = {
            "status": self.execution_status,
            "approved": self.approved,
        }
        if self.reason:
            payload["reason"] = self.reason
        if self.proposal is not None:
            payload["action"] = self.proposal.action
            payload["target_label"] = self.proposal.target.label
        return types.FunctionResponse(
            id=self.call_id,
            name=self.name,
            response=payload,
        )


@dataclass(slots=True)
class VoiceSessionEvents:
    """Privacy-safe telemetry and transcript history captured during a Live session."""

    input_transcripts: list[str] = field(default_factory=list)
    output_transcripts: list[str] = field(default_factory=list)
    dispatch_results: list[LiveToolDispatchResult] = field(default_factory=list)
    barge_in_count: int = 0
    reconnect_count: int = 0
    go_away_count: int = 0
    cancelled_call_ids: list[str] = field(default_factory=list)


class PolicyGatedToolDispatcher:
    """Routes every Gemini Live tool call through the exact Stage 3 Policy & Confirmation Wall."""

    def __init__(
        self,
        *,
        kill_switch: KillSwitch | None = None,
        stop_event: threading.Event | None = None,
        capture_fn: Callable[[], ScreenCapture] | None = capture_downscaled_screenshot,
        confirm_fn: Callable[..., bool] = request_user_confirmation,
        execute_fn: Callable[..., None] = execute_approved_action,
        input_fn: Callable[[str], str] = input,
        output_stream: TextIO | None = None,
        error_stream: TextIO | None = None,
        log_path: Path | str = DEFAULT_LOG_PATH,
        run_id: str | None = None,
    ) -> None:
        self.kill_switch = kill_switch
        self.stop_event = (
            stop_event
            if stop_event is not None
            else (kill_switch.stop_event if kill_switch is not None else threading.Event())
        )
        self.capture_fn = capture_fn
        self.confirm_fn = confirm_fn
        self.execute_fn = execute_fn
        self.input_fn = input_fn
        self.output_stream = output_stream if output_stream is not None else sys.stdout
        self.error_stream = error_stream if error_stream is not None else sys.stderr
        self.log_path = log_path
        self.run_id = run_id or uuid.uuid4().hex
        self._step_index = 0
        self._cancelled_ids: set[str] = set()
        self._barge_in_event = threading.Event()

    def trigger_barge_in(self, reason: str, *, log_event: bool = True) -> None:
        """Immediately halt pending non-destructive actions via shared stop signal."""
        self._barge_in_event.set()
        if self.kill_switch is not None:
            self.kill_switch.trigger(reason)
        else:
            self.stop_event.set()
        if log_event:
            append_security_event(
                event_type="voice_barge_in_stop",
                reason=reason,
                log_path=self.log_path,
            )

    def clear_barge_in(self) -> None:
        """Clear local barge-in flag (does not clear an externally triggered hardware kill switch)."""
        self._barge_in_event.clear()

    def cancel_call_ids(self, call_ids: Sequence[str]) -> None:
        """Mark server-cancelled tool call IDs so they never execute."""
        for call_id in call_ids:
            if call_id:
                self._cancelled_ids.add(call_id)

    def _is_halted(self, call_id: str | None) -> tuple[bool, str | None]:
        if call_id and call_id in self._cancelled_ids:
            return True, f"Tool call '{call_id}' was cancelled by barge-in."
        if self.stop_event.is_set():
            reason = (
                self.kill_switch.reason
                if self.kill_switch is not None and self.kill_switch.reason
                else "Global kill switch or voice stop triggered."
            )
            return True, reason
        if self._barge_in_event.is_set():
            return True, "Halted by voice barge-in interruption."
        return False, None

    def dispatch_call(
        self,
        *,
        call_id: str | None,
        name: str,
        args: dict[str, Any] | None,
    ) -> LiveToolDispatchResult:
        """Validate, policy-check, confirm, and execute a single Live tool call (zero bypasses)."""
        started_at = time.perf_counter()
        step_index = self._step_index
        self._step_index += 1

        halted, halt_reason = self._is_halted(call_id)
        if halted:
            append_action_log(
                proposed_action=None,
                approved=False,
                execution_status="aborted_by_kill_switch",
                command_to_proposal_ms=0.0,
                log_path=self.log_path,
                run_id=self.run_id,
                step_index=step_index,
                final_status="aborted_by_kill_switch",
                error=halt_reason,
            )
            return LiveToolDispatchResult(
                call_id=call_id,
                name=name,
                proposal=None,
                approved=False,
                execution_status="aborted_by_kill_switch",
                reason=halt_reason,
            )

        try:
            proposal = parse_function_call_to_proposal(name, args)
        except (ValueError, TypeError, ValidationError) as exc:
            error_msg = str(exc) or type(exc).__name__
            elapsed_ms = (time.perf_counter() - started_at) * 1000.0
            append_action_log(
                proposed_action=None,
                approved=False,
                execution_status="proposal_failed",
                command_to_proposal_ms=elapsed_ms,
                log_path=self.log_path,
                run_id=self.run_id,
                step_index=step_index,
                step_latency_ms=elapsed_ms,
                final_status="proposal_failed",
                error=error_msg,
            )
            return LiveToolDispatchResult(
                call_id=call_id,
                name=name,
                proposal=None,
                approved=False,
                execution_status="proposal_failed",
                reason=error_msg,
            )

        proposal_ms = (time.perf_counter() - started_at) * 1000.0

        # Non-bypassable Stage 3 policy check BEFORE confirmation.
        decision = evaluate_policy(proposal)
        if not decision.allowed:
            self.output_stream.write(format_proposal_for_terminal(proposal) + "\n")
            self.output_stream.flush()
            reason = decision.reason or "Blocked by local safety policy."
            self.error_stream.write(f"{reason}\n")
            self.error_stream.flush()
            elapsed_ms = (time.perf_counter() - started_at) * 1000.0
            append_action_log(
                proposed_action=proposal,
                approved=False,
                execution_status="blocked_by_policy",
                command_to_proposal_ms=proposal_ms,
                log_path=self.log_path,
                run_id=self.run_id,
                step_index=step_index,
                step_latency_ms=elapsed_ms,
                final_status="blocked_by_policy",
                error=reason,
            )
            return LiveToolDispatchResult(
                call_id=call_id,
                name=name,
                proposal=proposal,
                approved=False,
                execution_status="blocked_by_policy",
                reason=reason,
            )

        # Non-bypassable Stage 3 explicit user confirmation wall.
        approved = bool(
            self.confirm_fn(
                proposal,
                input_fn=self.input_fn,
                output_stream=self.output_stream,
            )
        )
        if not approved:
            reason = "Action denied by user confirmation wall."
            self.output_stream.write("Action DENIED. Nothing was executed.\n")
            self.output_stream.flush()
            elapsed_ms = (time.perf_counter() - started_at) * 1000.0
            append_action_log(
                proposed_action=proposal,
                approved=False,
                execution_status="denied",
                command_to_proposal_ms=proposal_ms,
                log_path=self.log_path,
                run_id=self.run_id,
                step_index=step_index,
                step_latency_ms=elapsed_ms,
                final_status="denied",
            )
            return LiveToolDispatchResult(
                call_id=call_id,
                name=name,
                proposal=proposal,
                approved=False,
                execution_status="denied",
                reason=reason,
            )

        halted, halt_reason = self._is_halted(call_id)
        if halted:
            elapsed_ms = (time.perf_counter() - started_at) * 1000.0
            append_action_log(
                proposed_action=proposal,
                approved=False,
                execution_status="aborted_by_kill_switch",
                command_to_proposal_ms=proposal_ms,
                log_path=self.log_path,
                run_id=self.run_id,
                step_index=step_index,
                step_latency_ms=elapsed_ms,
                final_status="aborted_by_kill_switch",
                error=halt_reason,
            )
            return LiveToolDispatchResult(
                call_id=call_id,
                name=name,
                proposal=proposal,
                approved=False,
                execution_status="aborted_by_kill_switch",
                reason=halt_reason,
            )

        screenshot: ScreenCapture | None = None
        if (
            self.capture_fn is not None
            and proposal.action in ("click", "type")
            and proposal.target.x is not None
            and proposal.target.y is not None
        ):
            try:
                screenshot = self.capture_fn()
            except Exception as exc:  # noqa: BLE001 — fail closed if coordinate capture fails
                error_msg = f"Failed to capture screen for coordinate action: {exc}"
                elapsed_ms = (time.perf_counter() - started_at) * 1000.0
                append_action_log(
                    proposed_action=proposal,
                    approved=True,
                    execution_status="execution_failed",
                    command_to_proposal_ms=proposal_ms,
                    log_path=self.log_path,
                    run_id=self.run_id,
                    step_index=step_index,
                    step_latency_ms=elapsed_ms,
                    final_status="execution_failed",
                    error=error_msg,
                )
                return LiveToolDispatchResult(
                    call_id=call_id,
                    name=name,
                    proposal=proposal,
                    approved=True,
                    execution_status="execution_failed",
                    reason=error_msg,
                )

        try:
            if self.execute_fn is execute_approved_action:
                self.execute_fn(
                    proposal,
                    token=ApprovedExecutionToken(approved=True),
                    screenshot=screenshot,
                    stop_event=self.stop_event,
                    security_log_path=self.log_path,
                )
            else:
                self.execute_fn(
                    proposal,
                    token=ApprovedExecutionToken(approved=True),
                    screenshot=screenshot,
                )
        except KillSwitchTriggeredError as exc:
            error_msg = str(exc) or "Execution aborted by kill switch."
            elapsed_ms = (time.perf_counter() - started_at) * 1000.0
            append_action_log(
                proposed_action=proposal,
                approved=True,
                execution_status="aborted_by_kill_switch",
                command_to_proposal_ms=proposal_ms,
                log_path=self.log_path,
                run_id=self.run_id,
                step_index=step_index,
                step_latency_ms=elapsed_ms,
                final_status="aborted_by_kill_switch",
                error=error_msg,
            )
            return LiveToolDispatchResult(
                call_id=call_id,
                name=name,
                proposal=proposal,
                approved=True,
                execution_status="aborted_by_kill_switch",
                reason=error_msg,
            )
        except (
            PasswordFieldBlockedError,
            ExecutionError,
            PermissionError,
            RuntimeError,
            ValueError,
            OSError,
        ) as exc:
            error_msg = str(exc) or type(exc).__name__
            status: ExecutionStatus = (
                "blocked_by_policy"
                if isinstance(exc, PasswordFieldBlockedError)
                else "execution_failed"
            )
            elapsed_ms = (time.perf_counter() - started_at) * 1000.0
            append_action_log(
                proposed_action=proposal,
                approved=True,
                execution_status=status,
                command_to_proposal_ms=proposal_ms,
                log_path=self.log_path,
                run_id=self.run_id,
                step_index=step_index,
                step_latency_ms=elapsed_ms,
                final_status=status,
                error=error_msg,
            )
            return LiveToolDispatchResult(
                call_id=call_id,
                name=name,
                proposal=proposal,
                approved=True,
                execution_status=status,
                reason=error_msg,
            )

        elapsed_ms = (time.perf_counter() - started_at) * 1000.0
        append_action_log(
            proposed_action=proposal,
            approved=True,
            execution_status="executed",
            command_to_proposal_ms=proposal_ms,
            log_path=self.log_path,
            run_id=self.run_id,
            step_index=step_index,
            ttfa_ms=elapsed_ms,
            step_latency_ms=elapsed_ms,
            final_status="completed",
        )
        return LiveToolDispatchResult(
            call_id=call_id,
            name=name,
            proposal=proposal,
            approved=True,
            execution_status="executed",
        )


def resolve_live_model(model: str | None = None) -> str:
    """Resolve the configured Gemini Live model ID (defaults to `gemini-live-1`)."""
    load_dotenv(override=False)
    resolved = (model or os.environ.get("SAYRUN_LIVE_MODEL") or DEFAULT_LIVE_MODEL).strip()
    if not resolved:
        raise ValueError("Gemini Live model ID must not be empty.")
    return resolved


def create_live_genai_client(*, api_version: str = DEFAULT_API_VERSION) -> genai.Client:
    """Construct a `google.genai.Client` configured for the Gemini Live API."""
    load_dotenv(override=False)
    api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    if not api_key or not api_key.strip():
        raise RuntimeError(
            "Missing GEMINI_API_KEY. Set GEMINI_API_KEY in your local .env or environment."
        )
    return genai.Client(api_key=api_key.strip(), http_options={"api_version": api_version})


def build_live_connect_config(
    *,
    system_instruction: str = LIVE_SYSTEM_INSTRUCTION,
    session_resumption_handle: str | None = None,
    response_modalities: Sequence[str] = ("AUDIO",),
    tools: Sequence[types.Tool] | None = None,
) -> types.LiveConnectConfig:
    """Build a `LiveConnectConfig` compliant with 2026 `gemini-live-1` requirements.

    Note: `gemini-live-1` does not support `session_resumption.transparent=True`, so only
    explicit `handle`-based resumption is configured when a prior handle is available.
    """
    resumption = (
        types.SessionResumptionConfig(handle=session_resumption_handle)
        if session_resumption_handle
        else types.SessionResumptionConfig()
    )
    resolved_tools = list(tools) if tools is not None else build_action_tools()
    return types.LiveConnectConfig(
        response_modalities=[types.Modality(m) if isinstance(m, str) else m for m in response_modalities],
        system_instruction=system_instruction,
        tools=resolved_tools,
        input_audio_transcription=types.AudioTranscriptionConfig(),
        output_audio_transcription=types.AudioTranscriptionConfig(),
        session_resumption=resumption,
    )


class GeminiLiveClient:
    """Persistent `asyncio` Gemini Live API session with reconnect, audio streaming, and barge-in."""

    def __init__(
        self,
        *,
        client: Any | None = None,
        model: str | None = None,
        dispatcher: PolicyGatedToolDispatcher | None = None,
        kill_switch: KillSwitch | None = None,
        audio_queue: asyncio.Queue[bytes] | None = None,
        response_modalities: Sequence[str] = ("AUDIO",),
        system_instruction: str = LIVE_SYSTEM_INSTRUCTION,
        max_reconnect_attempts: int = DEFAULT_MAX_RECONNECT_ATTEMPTS,
        reconnect_backoff_s: float = DEFAULT_RECONNECT_BACKOFF_S,
        reconnect_max_backoff_s: float = DEFAULT_RECONNECT_MAX_BACKOFF_S,
        on_input_transcript: Callable[[str], None] | None = None,
        on_output_transcript: Callable[[str], None] | None = None,
        on_barge_in: Callable[[str], None] | None = None,
        on_audio_output: Callable[[bytes], None] | None = None,
        sleep_fn: Callable[[float], Any] = asyncio.sleep,
    ) -> None:
        self._client = client
        self.model = resolve_live_model(model)
        self.kill_switch = kill_switch
        self.dispatcher = dispatcher or PolicyGatedToolDispatcher(kill_switch=kill_switch)
        self.audio_queue: asyncio.Queue[bytes] = (
            audio_queue
            if audio_queue is not None
            else asyncio.Queue(maxsize=DEFAULT_AUDIO_QUEUE_MAXSIZE)
        )
        self.response_modalities = tuple(response_modalities)
        self.system_instruction = system_instruction
        self.max_reconnect_attempts = max(0, max_reconnect_attempts)
        self.reconnect_backoff_s = max(0.0, reconnect_backoff_s)
        self.reconnect_max_backoff_s = max(self.reconnect_backoff_s, reconnect_max_backoff_s)
        self.on_input_transcript = on_input_transcript
        self.on_output_transcript = on_output_transcript
        self.on_barge_in = on_barge_in
        self.on_audio_output = on_audio_output
        self._sleep_fn = sleep_fn

        self.events = VoiceSessionEvents()
        self.resumption_handle: str | None = None
        self._shutdown_event = asyncio.Event()
        self._text_queue: asyncio.Queue[str] = asyncio.Queue()
        self._active_session: Any | None = None
        self._runner_task: asyncio.Task[None] | None = None
        self._connected_event = asyncio.Event()
        self._state: Literal["idle", "running", "stopping", "stopped"] = "idle"

    @property
    def state(self) -> str:
        return self._state

    @property
    def is_connected(self) -> bool:
        return self._active_session is not None

    def _ensure_client(self) -> Any:
        if self._client is None:
            self._client = create_live_genai_client()
        return self._client

    def _connect_cm(self) -> Any:
        client = self._ensure_client()
        config = build_live_connect_config(
            system_instruction=self.system_instruction,
            session_resumption_handle=self.resumption_handle,
            response_modalities=self.response_modalities,
        )
        return client.aio.live.connect(model=self.model, config=config)

    async def enqueue_text(self, text: str) -> None:
        """Queue a user text utterance to send on the active Live session."""
        cleaned = text.strip()
        if cleaned:
            await self._text_queue.put(cleaned)

    async def wait_connected(self, timeout_s: float = 10.0) -> bool:
        """Wait until the WebSocket session connects (or return False on timeout)."""
        try:
            await asyncio.wait_for(self._connected_event.wait(), timeout=timeout_s)
            return True
        except TimeoutError:
            return False

    def _notify_barge_in(self, reason: str) -> None:
        self.events.barge_in_count += 1
        self.dispatcher.trigger_barge_in(reason)
        if self.on_barge_in is not None:
            try:
                self.on_barge_in(reason)
            except Exception:  # noqa: BLE001, S110 — callback must not break session teardown
                pass

    async def _send_loop(self, session: Any, reconnect_event: asyncio.Event) -> None:
        while not self._shutdown_event.is_set() and not reconnect_event.is_set():
            audio_task = asyncio.create_task(self.audio_queue.get())
            text_task = asyncio.create_task(self._text_queue.get())
            stop_task = asyncio.create_task(self._shutdown_event.wait())
            reconn_task = asyncio.create_task(reconnect_event.wait())
            done, pending = await asyncio.wait(
                {audio_task, text_task, stop_task, reconn_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)

            if stop_task in done or reconn_task in done:
                return

            if audio_task in done:
                chunk = audio_task.result()
                if chunk:
                    await session.send_realtime_input(
                        audio=types.Blob(data=chunk, mime_type=DEFAULT_AUDIO_MIME_TYPE)
                    )

            if text_task in done:
                text = text_task.result()
                if text:
                    if is_stop_command(text):
                        self._notify_barge_in(f"Voice/text stop command received: '{text}'.")
                        continue
                    await session.send_realtime_input(text=text)

    async def _handle_server_message(self, session: Any, message: Any) -> bool:
        """Process one `LiveServerMessage`. Returns True if reconnect is requested."""
        # 1. Track explicit session resumption handle for gemini-live-1 reconnects.
        resumption_update = getattr(message, "session_resumption_update", None)
        if resumption_update is not None:
            new_handle = getattr(resumption_update, "new_handle", None)
            resumable = getattr(resumption_update, "resumable", True)
            if new_handle and resumable is not False:
                self.resumption_handle = new_handle

        # 2. Server-requested graceful reconnect before WebSocket TTL expiration.
        go_away = getattr(message, "go_away", None)
        if go_away is not None:
            self.events.go_away_count += 1
            return True

        # 3. Tool call cancellation (barge-in mid-execution).
        cancellation = getattr(message, "tool_call_cancellation", None)
        if cancellation is not None:
            ids = list(getattr(cancellation, "ids", None) or [])
            if ids:
                self.events.cancelled_call_ids.extend(ids)
                self.dispatcher.cancel_call_ids(ids)
            self._notify_barge_in("Server cancelled pending tool call(s) due to barge-in.")

        # 4. Transcripts, audio output, and server-side interruption signal.
        server_content = getattr(message, "server_content", None)
        if server_content is not None:
            if getattr(server_content, "interrupted", False):
                self._notify_barge_in("Gemini Live reported user barge-in interruption.")

            input_transcription = getattr(server_content, "input_transcription", None)
            if input_transcription is not None:
                text = getattr(input_transcription, "text", None)
                if isinstance(text, str) and text.strip():
                    cleaned = text.strip()
                    self.events.input_transcripts.append(cleaned)
                    if self.on_input_transcript is not None:
                        self.on_input_transcript(cleaned)
                    if is_stop_command(cleaned):
                        self._notify_barge_in(f"Voice stop command detected: '{cleaned}'.")

            output_transcription = getattr(server_content, "output_transcription", None)
            if output_transcription is not None:
                text = getattr(output_transcription, "text", None)
                if isinstance(text, str) and text.strip():
                    cleaned = text.strip()
                    self.events.output_transcripts.append(cleaned)
                    if self.on_output_transcript is not None:
                        self.on_output_transcript(cleaned)

            if self.on_audio_output is not None:
                model_turn = getattr(server_content, "model_turn", None)
                for part in getattr(model_turn, "parts", None) or ():
                    inline_data = getattr(part, "inline_data", None)
                    data = getattr(inline_data, "data", None)
                    if isinstance(data, (bytes, bytearray)) and data:
                        self.on_audio_output(bytes(data))

        # 5. Route EVERY emitted tool call through Stage 3 Policy & Confirmation Wall.
        tool_call = getattr(message, "tool_call", None)
        if tool_call is not None:
            function_calls = list(getattr(tool_call, "function_calls", None) or [])
            responses: list[types.FunctionResponse] = []
            for call in function_calls:
                call_id = getattr(call, "id", None)
                call_name = getattr(call, "name", "")
                call_args = getattr(call, "args", None)
                result = await asyncio.to_thread(
                    self.dispatcher.dispatch_call,
                    call_id=call_id,
                    name=call_name,
                    args=call_args,
                )
                self.events.dispatch_results.append(result)
                responses.append(result.to_function_response())
            if responses and not self._shutdown_event.is_set():
                await session.send_tool_response(function_responses=responses)

        return False

    async def _receive_loop(self, session: Any, reconnect_event: asyncio.Event) -> None:
        # In google-genai, session.receive() yields one turn and ends at turn_complete.
        # Loop continuously until shutdown, go_away, or an actual socket close/error.
        while not self._shutdown_event.is_set() and not reconnect_event.is_set():
            received_any = False
            async for message in session.receive():
                received_any = True
                if self._shutdown_event.is_set():
                    return
                should_reconnect = await self._handle_server_message(session, message)
                if should_reconnect:
                    reconnect_event.set()
                    return
            if not received_any:
                # Server closed stream cleanly with no more messages.
                return

    async def run(self) -> None:
        """Maintain the persistent Live session with exponential-backoff reconnect until stopped."""
        self._state = "running"
        self._shutdown_event.clear()
        attempt = 0

        try:
            while not self._shutdown_event.is_set():
                reconnect_event = asyncio.Event()
                try:
                    async with self._connect_cm() as session:
                        self._active_session = session
                        self._connected_event.set()
                        attempt = 0

                        send_task = asyncio.create_task(self._send_loop(session, reconnect_event))
                        recv_task = asyncio.create_task(self._receive_loop(session, reconnect_event))
                        done, pending = await asyncio.wait(
                            {send_task, recv_task},
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        for task in pending:
                            task.cancel()
                        await asyncio.gather(*pending, return_exceptions=True)

                        for task in done:
                            exc = task.exception()
                            if exc is not None and not isinstance(exc, asyncio.CancelledError):
                                raise exc

                        if self._shutdown_event.is_set():
                            return

                        # Either GoAway requested reconnect or receive stream ended unexpectedly.
                        self.events.reconnect_count += 1
                        if self.events.reconnect_count > self.max_reconnect_attempts:
                            return
                        delay_s = min(
                            self.reconnect_backoff_s * (2**attempt),
                            self.reconnect_max_backoff_s,
                        )
                        if delay_s > 0:
                            await self._maybe_await(self._sleep_fn(delay_s))
                except asyncio.CancelledError:
                    raise
                except Exception:
                    if self._shutdown_event.is_set():
                        return
                    attempt += 1
                    self.events.reconnect_count += 1
                    if attempt > self.max_reconnect_attempts:
                        raise
                    delay_s = min(
                        self.reconnect_backoff_s * (2 ** (attempt - 1)),
                        self.reconnect_max_backoff_s,
                    )
                    if delay_s > 0:
                        await self._maybe_await(self._sleep_fn(delay_s))
                finally:
                    self._active_session = None
                    self._connected_event.clear()
        finally:
            self._active_session = None
            self._connected_event.clear()
            self._state = "stopped"

    @staticmethod
    async def _maybe_await(value: Any) -> Any:
        if inspect.isawaitable(value):
            return await value
        return value

    def start(self) -> asyncio.Task[None]:
        """Start the persistent Live session in the running asyncio event loop."""
        if self._runner_task is None or self._runner_task.done():
            self._runner_task = asyncio.create_task(self.run())
        return self._runner_task

    async def stop(self) -> None:
        """Cleanly tear down the active Live session and background tasks."""
        self._state = "stopping"
        self._shutdown_event.set()
        session = self._active_session
        if session is not None:
            close_fn = getattr(session, "close", None)
            if callable(close_fn):
                try:
                    await self._maybe_await(close_fn())
                except Exception:  # noqa: BLE001, S110 — teardown must not raise
                    pass
        task = self._runner_task
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self._runner_task = None
        self._active_session = None
        self._connected_event.clear()
        self._state = "stopped"

    async def __aenter__(self) -> Self:
        self.start()
        return self

    async def __aexit__(self, _exc_type: object, _exc: object, _tb: object) -> None:
        await self.stop()
