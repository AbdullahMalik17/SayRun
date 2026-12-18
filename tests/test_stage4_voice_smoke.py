"""Stage 4 smoke tests for Gemini Live API voice streaming, barge-in, and policy routing."""

from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from sayrun.safety.kill_switch import KillSwitch
from sayrun.voice.live_client import (
    ACTION_TOOL_NAME,
    DEFAULT_AUDIO_MIME_TYPE,
    DEFAULT_CHANNELS,
    DEFAULT_LIVE_MODEL,
    DEFAULT_SAMPLE_RATE_HZ,
    GeminiLiveClient,
    MicrophoneAudioStream,
    PolicyGatedToolDispatcher,
    build_live_connect_config,
    is_stop_command,
    parse_function_call_to_proposal,
)


class _FakeRawInputStream:
    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.callback = kwargs["callback"]
        self.started = False
        self.stopped = False
        self.closed = False

    def start(self) -> None:
        self.started = True

    def stop(self) -> None:
        self.stopped = True

    def close(self) -> None:
        self.closed = True

    def emit(self, pcm_bytes: bytes) -> None:
        self.callback(pcm_bytes, len(pcm_bytes) // 2, None, None)


class _FakeLiveSession:
    def __init__(self, messages: list[Any], *, on_send_audio: asyncio.Event | None = None) -> None:
        self._messages = list(messages)
        self._delivered = False
        self.sent_audio: list[Any] = []
        self.sent_text: list[str] = []
        self.sent_client_content: list[Any] = []
        self.sent_tool_responses: list[Any] = []
        self.closed = False
        self._on_send_audio = on_send_audio

    async def send_realtime_input(
        self,
        *,
        audio: Any = None,
        text: str | None = None,
        **_kwargs: Any,
    ) -> None:
        if audio is not None:
            self.sent_audio.append(audio)
            if self._on_send_audio is not None:
                self._on_send_audio.set()
        if text is not None:
            self.sent_text.append(text)

    async def send_client_content(self, *, turns: Any = None, turn_complete: bool = True) -> None:
        self.sent_client_content.append((turns, turn_complete))

    async def send_tool_response(self, *, function_responses: Any) -> None:
        self.sent_tool_responses.extend(function_responses)

    async def receive(self):
        if self._delivered:
            return
        self._delivered = True
        for msg in self._messages:
            yield msg
            await asyncio.sleep(0)

    async def close(self) -> None:
        self.closed = True


class _FakeConnectCM:
    def __init__(self, session: _FakeLiveSession) -> None:
        self._session = session

    async def __aenter__(self) -> _FakeLiveSession:
        return self._session

    async def __aexit__(self, _exc_type: object, _exc: object, _tb: object) -> None:
        await self._session.close()


class _FakeGenAIClient:
    def __init__(self, sessions: list[_FakeLiveSession | Exception]) -> None:
        self._sessions = list(sessions)
        self.connect_calls: list[tuple[str, Any]] = []
        self.aio = SimpleNamespace(live=SimpleNamespace(connect=self._connect))

    def _connect(self, *, model: str, config: Any) -> _FakeConnectCM:
        self.connect_calls.append((model, config))
        item = self._sessions.pop(0)
        if isinstance(item, Exception):
            raise item
        return _FakeConnectCM(item)


def test_build_live_connect_config_uses_gemini_live_1_constraints() -> None:
    config = build_live_connect_config(session_resumption_handle="handle-abc")
    assert DEFAULT_LIVE_MODEL == "gemini-live-1"
    assert config.session_resumption is not None
    assert config.session_resumption.handle == "handle-abc"
    # gemini-live-1 rejects transparent=True session resumption.
    assert not config.session_resumption.transparent
    assert config.input_audio_transcription is not None
    assert config.output_audio_transcription is not None
    assert config.tools is not None
    assert config.tools[0].function_declarations[0].name == ACTION_TOOL_NAME


def test_microphone_audio_stream_enqueues_16khz_pcm_with_backpressure() -> None:
    async def _run() -> None:
        loop = asyncio.get_running_loop()
        q: asyncio.Queue[bytes] = asyncio.Queue(maxsize=2)
        created: list[_FakeRawInputStream] = []

        def _factory(**kwargs: Any) -> _FakeRawInputStream:
            stream = _FakeRawInputStream(**kwargs)
            created.append(stream)
            return stream

        mic = MicrophoneAudioStream(q, loop=loop, stream_factory=_factory)
        mic.start()
        assert len(created) == 1
        assert created[0].started is True
        assert created[0].kwargs["samplerate"] == DEFAULT_SAMPLE_RATE_HZ
        assert created[0].kwargs["channels"] == DEFAULT_CHANNELS
        assert created[0].kwargs["dtype"] == "int16"

        created[0].emit(b"\x01\x02")
        created[0].emit(b"\x03\x04")
        created[0].emit(b"\x05\x06")
        await asyncio.sleep(0)

        assert mic.dropped_chunks == 1
        assert q.get_nowait() == b"\x03\x04"
        assert q.get_nowait() == b"\x05\x06"

        mic.stop()
        assert created[0].stopped is True
        assert created[0].closed is True

    asyncio.run(_run())


@pytest.mark.parametrize(
    ("phrase", "expected"),
    [
        ("stop", True),
        ("Please stop right now", True),
        ("cancel", True),
        ("never mind", True),
        ("ruko", True),
        ("rok do", True),
        ("band karo", True),
        ("رکو", True),
        ("روک دو", True),
        ("Open Notepad and type hello", False),
        ("Notepad kholo aur salam likho", False),
        ("", False),
    ],
)
def test_is_stop_command_english_and_urdu(phrase: str, expected: bool) -> None:
    assert is_stop_command(phrase) is expected


def test_parse_function_call_fails_closed_on_malformed_or_extra_args() -> None:
    with pytest.raises(ValueError, match="Unsupported tool call"):
        parse_function_call_to_proposal("run_shell", {"cmd": "dir"})

    with pytest.raises(ValueError, match="Unexpected tool call argument"):
        parse_function_call_to_proposal(
            ACTION_TOOL_NAME,
            {
                "action": "open_app",
                "label": "Notepad",
                "app_name": "notepad.exe",
                "reasoning": "Open Notepad.",
                "risk_level": "low",
                "bypass_policy": True,
            },
        )


def test_dispatcher_enforces_stage3_policy_confirmation_and_redaction(tmp_path: Path) -> None:
    log_path = tmp_path / "actions.jsonl"
    executed: list[tuple[str, str | None]] = []

    def _exec(proposal: Any, *, token: Any, screenshot: Any = None) -> None:
        assert token.approved is True
        executed.append((proposal.action, proposal.target.text))

    dispatcher = PolicyGatedToolDispatcher(
        capture_fn=None,
        confirm_fn=lambda proposal, **_kw: True,
        execute_fn=_exec,
        output_stream=io.StringIO(),
        error_stream=io.StringIO(),
        log_path=log_path,
    )

    # 1. Blocked shell app — never confirmed or executed.
    shell_res = dispatcher.dispatch_call(
        call_id="c1",
        name=ACTION_TOOL_NAME,
        args={
            "action": "open_app",
            "label": "Command Prompt",
            "app_name": "cmd.exe",
            "reasoning": "Run shell.",
            "risk_level": "low",
        },
    )
    assert shell_res.execution_status == "blocked_by_policy"
    assert executed == []

    # 2. Blocked credential target — hard-blocked by Stage 3 policy.
    pw_res = dispatcher.dispatch_call(
        call_id="c2",
        name=ACTION_TOOL_NAME,
        args={
            "action": "type",
            "label": "Password input field",
            "text": "supersecret123",
            "reasoning": "Enter password.",
            "risk_level": "low",
        },
    )
    assert pw_res.execution_status == "blocked_by_policy"
    assert executed == []

    # 3. Allowed Notepad open + type hello (confirmed).
    open_res = dispatcher.dispatch_call(
        call_id="c3",
        name=ACTION_TOOL_NAME,
        args={
            "action": "open_app",
            "label": "Notepad",
            "app_name": "notepad.exe",
            "reasoning": "Open Notepad.",
            "risk_level": "low",
        },
    )
    type_res = dispatcher.dispatch_call(
        call_id="c4",
        name=ACTION_TOOL_NAME,
        args={
            "action": "type",
            "label": "Notepad editor",
            "text": "hello",
            "reasoning": "Type hello.",
            "risk_level": "low",
        },
    )
    assert open_res.execution_status == "executed"
    assert type_res.execution_status == "executed"
    assert executed == [("open_app", None), ("type", "hello")]

    # Ensure typed payloads and secrets are redacted from JSONL logs.
    raw_log = log_path.read_text(encoding="utf-8")
    assert "supersecret123" not in raw_log
    records = [json.loads(line) for line in raw_log.splitlines() if line.strip()]
    type_records = [r for r in records if (r.get("proposed_action") or {}).get("action") == "type"]
    assert all(r["proposed_action"]["target"]["text"].startswith("<redacted:") for r in type_records)


def test_dispatcher_denial_and_kill_switch_halt_execution(tmp_path: Path) -> None:
    executed: list[str] = []
    kill_switch = KillSwitch()
    dispatcher = PolicyGatedToolDispatcher(
        kill_switch=kill_switch,
        capture_fn=None,
        confirm_fn=lambda _p, **_kw: False,
        execute_fn=lambda p, **_kw: executed.append(p.action),
        output_stream=io.StringIO(),
        error_stream=io.StringIO(),
        log_path=tmp_path / "actions.jsonl",
    )

    denied_res = dispatcher.dispatch_call(
        call_id="d1",
        name=ACTION_TOOL_NAME,
        args={
            "action": "open_app",
            "label": "Notepad",
            "app_name": "notepad.exe",
            "reasoning": "Open Notepad.",
            "risk_level": "low",
        },
    )
    assert denied_res.execution_status == "denied"
    assert executed == []

    # Hardware kill switch stops subsequent tool calls immediately.
    kill_switch.trigger("Ctrl+Alt+X pressed.")
    aborted_res = dispatcher.dispatch_call(
        call_id="d2",
        name=ACTION_TOOL_NAME,
        args={
            "action": "open_app",
            "label": "Notepad",
            "app_name": "notepad.exe",
            "reasoning": "Open Notepad.",
            "risk_level": "low",
        },
    )
    assert aborted_res.execution_status == "aborted_by_kill_switch"
    assert executed == []


def test_live_client_reconnects_with_resumption_handle_and_handles_barge_in(tmp_path: Path) -> None:
    async def _run() -> None:
        audio_sent = asyncio.Event()
        executed: list[tuple[str, str | None]] = []
        kill_switch = KillSwitch()
        dispatcher = PolicyGatedToolDispatcher(
            kill_switch=kill_switch,
            capture_fn=None,
            confirm_fn=lambda _p, **_kw: True,
            execute_fn=lambda p, **_kw: executed.append((p.action, p.target.text)),
            output_stream=io.StringIO(),
            error_stream=io.StringIO(),
            log_path=tmp_path / "actions.jsonl",
        )

        # Session 1 emits resumption handle + English tool calls, then GoAway.
        s1_messages = [
            SimpleNamespace(
                session_resumption_update=SimpleNamespace(new_handle="resume-tok-1", resumable=True),
                go_away=None,
                tool_call_cancellation=None,
                server_content=None,
                tool_call=None,
            ),
            SimpleNamespace(
                session_resumption_update=None,
                go_away=None,
                tool_call_cancellation=None,
                server_content=SimpleNamespace(
                    interrupted=False,
                    input_transcription=SimpleNamespace(text="Open Notepad and type hello"),
                    output_transcription=None,
                    model_turn=None,
                ),
                tool_call=SimpleNamespace(
                    function_calls=[
                        SimpleNamespace(
                            id="en-1",
                            name=ACTION_TOOL_NAME,
                            args={
                                "action": "open_app",
                                "label": "Notepad",
                                "app_name": "notepad.exe",
                                "reasoning": "Open Notepad.",
                                "risk_level": "low",
                            },
                        ),
                        SimpleNamespace(
                            id="en-2",
                            name=ACTION_TOOL_NAME,
                            args={
                                "action": "type",
                                "label": "Notepad editor",
                                "text": "hello",
                                "reasoning": "Type hello.",
                                "risk_level": "low",
                            },
                        ),
                    ]
                ),
            ),
            SimpleNamespace(
                session_resumption_update=None,
                go_away=SimpleNamespace(time_left="5s"),
                tool_call_cancellation=None,
                server_content=None,
                tool_call=None,
            ),
        ]

        # Session 2 receives voice barge-in ("stop") followed by a pending tool call that must abort.
        s2_messages = [
            SimpleNamespace(
                session_resumption_update=None,
                go_away=None,
                tool_call_cancellation=SimpleNamespace(ids=["late-1"]),
                server_content=SimpleNamespace(
                    interrupted=True,
                    input_transcription=SimpleNamespace(text="stop"),
                    output_transcription=None,
                    model_turn=None,
                ),
                tool_call=SimpleNamespace(
                    function_calls=[
                        SimpleNamespace(
                            id="late-1",
                            name=ACTION_TOOL_NAME,
                            args={
                                "action": "type",
                                "label": "Notepad editor",
                                "text": "should not run",
                                "reasoning": "Late call.",
                                "risk_level": "low",
                            },
                        )
                    ]
                ),
            ),
        ]

        s1 = _FakeLiveSession(s1_messages, on_send_audio=audio_sent)
        s2 = _FakeLiveSession(s2_messages)
        fake_client = _FakeGenAIClient([s1, ConnectionError("transient drop"), s2])

        q: asyncio.Queue[bytes] = asyncio.Queue(maxsize=4)
        q.put_nowait(b"\x00\x01" * 16)

        live = GeminiLiveClient(
            client=fake_client,
            dispatcher=dispatcher,
            kill_switch=kill_switch,
            audio_queue=q,
            max_reconnect_attempts=2,
            reconnect_backoff_s=0.0,
        )

        task = live.start()
        await asyncio.wait_for(task, timeout=3.0)

        # Reconnect used the saved handle from Session 1.
        assert len(fake_client.connect_calls) == 3
        assert fake_client.connect_calls[1][1].session_resumption.handle == "resume-tok-1"
        assert fake_client.connect_calls[2][1].session_resumption.handle == "resume-tok-1"
        assert live.events.go_away_count == 1
        assert live.events.barge_in_count >= 1
        assert kill_switch.is_triggered is True
        assert "late-1" in live.events.cancelled_call_ids

        # Audio chunk was framed as 16kHz PCM.
        assert s1.sent_audio
        assert s1.sent_audio[0].mime_type == DEFAULT_AUDIO_MIME_TYPE

        # English actions executed; late post-barge-in action was blocked.
        assert executed == [("open_app", None), ("type", "hello")]
        statuses = [r.execution_status for r in live.events.dispatch_results]
        assert statuses == ["executed", "executed", "aborted_by_kill_switch"]

        await live.stop()
        assert live.state == "stopped"

    asyncio.run(_run())
