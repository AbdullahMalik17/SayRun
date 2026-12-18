"""Stage 2 closed-loop, guardrail (max_steps, stuck detector, timeout/retry), and JSONL tests."""

from __future__ import annotations

import io
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

# Ensure `src/` is importable even when running `pytest` without editable installation.
_SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))


def _install_optional_runtime_stubs_if_missing() -> None:
    """Allow unit tests to run in bare CI environments that only install ruff + pytest."""
    try:
        import mss as _mss  # noqa: F401
    except ImportError:
        fake_mss_ctor = MagicMock()
        sys.modules["mss"] = SimpleNamespace(MSS=fake_mss_ctor, mss=fake_mss_ctor)  # type: ignore[assignment]

    try:
        import pynput as _pynput  # noqa: F401
    except ImportError:
        key_ns = SimpleNamespace(
            alt="alt",
            alt_l="alt_l",
            alt_r="alt_r",
            backspace="backspace",
            caps_lock="caps_lock",
            cmd="cmd",
            ctrl="ctrl",
            ctrl_l="ctrl_l",
            ctrl_r="ctrl_r",
            delete="delete",
            down="down",
            end="end",
            enter="enter",
            esc="esc",
            f1="f1",
            f2="f2",
            f3="f3",
            f4="f4",
            f5="f5",
            f6="f6",
            f7="f7",
            f8="f8",
            f9="f9",
            f10="f10",
            f11="f11",
            f12="f12",
            home="home",
            insert="insert",
            left="left",
            page_down="page_down",
            page_up="page_up",
            right="right",
            shift="shift",
            shift_l="shift_l",
            shift_r="shift_r",
            space="space",
            tab="tab",
            up="up",
        )
        button_ns = SimpleNamespace(left="left", right="right")
        sys.modules["pynput"] = SimpleNamespace()  # type: ignore[assignment]
        sys.modules["pynput.keyboard"] = SimpleNamespace(Controller=MagicMock, Key=key_ns)  # type: ignore[assignment]
        sys.modules["pynput.mouse"] = SimpleNamespace(Button=button_ns, Controller=MagicMock)  # type: ignore[assignment]

    try:
        from google import genai as _genai  # noqa: F401
    except ImportError:
        class _FakeGenerateContentConfig:
            def __init__(self, **kwargs: Any) -> None:
                self.kwargs = kwargs

        class _FakePart:
            @staticmethod
            def from_bytes(*, data: bytes, mime_type: str) -> dict[str, Any]:
                return {"data": data, "mime_type": mime_type}

        fake_types = SimpleNamespace(
            GenerateContentConfig=_FakeGenerateContentConfig,
            Part=_FakePart,
        )
        fake_genai = SimpleNamespace(Client=MagicMock, types=fake_types)
        google_pkg = sys.modules.setdefault("google", SimpleNamespace())
        google_pkg.genai = fake_genai  # type: ignore[attr-defined]
        sys.modules["google.genai"] = fake_genai  # type: ignore[assignment]
        sys.modules["google.genai.types"] = fake_types  # type: ignore[assignment]

    try:
        import dotenv as _dotenv  # noqa: F401
    except ImportError:
        sys.modules["dotenv"] = SimpleNamespace(load_dotenv=lambda **_: False)  # type: ignore[assignment]

    try:
        from PIL import Image as _image  # noqa: F401
    except ImportError:
        fake_image = SimpleNamespace(
            Resampling=SimpleNamespace(LANCZOS=1),
            frombytes=MagicMock(),
        )
        sys.modules["PIL"] = SimpleNamespace(Image=fake_image)  # type: ignore[assignment]
        sys.modules["PIL.Image"] = fake_image  # type: ignore[assignment]


_install_optional_runtime_stubs_if_missing()

from pydantic import ValidationError

from sayrun.adapters.gemini import (
    ProposalError,
    StepTimeoutError,
    propose_next_action,
)
from sayrun.adapters.screenshot import verify_screen_changed
from sayrun.cli import main
from sayrun.core.runner import DEFAULT_MAX_STEPS, run_command_loop
from sayrun.core.schemas import (
    ActionTarget,
    ScreenCapture,
    StepHistoryEntry,
    StepProposal,
)


def _make_screen(tag: bytes) -> ScreenCapture:
    return ScreenCapture(
        jpeg_bytes=b"\xff\xd8\xff\xe0" + tag + b"\xff\xd9",
        image_width=1280,
        image_height=720,
        origin_left=0,
        origin_top=0,
        physical_width=1920,
        physical_height=1080,
    )


def test_closed_loop_observe_reason_approve_act_verify_completes_and_logs_extended_jsonl(
    tmp_path: Path,
) -> None:
    """Verify full Observe -> Reason -> Approve -> Act -> Verify lifecycle and JSONL schema."""
    phases: list[str] = []
    # 5 captures: step0-observe, step0-verify, step1-observe, step1-verify, step2-observe
    frames = [
        _make_screen(b"desktop"),
        _make_screen(b"notepad_blank"),
        _make_screen(b"notepad_blank"),
        _make_screen(b"notepad_hello"),
        _make_screen(b"notepad_hello"),
    ]
    capture_idx = 0

    def _capture() -> ScreenCapture:
        nonlocal capture_idx
        frame = frames[capture_idx]
        phases.append(f"capture:{capture_idx}")
        capture_idx += 1
        return frame

    observed_histories: list[tuple[StepHistoryEntry, ...]] = []

    def _propose(
        cmd: str,
        _sc: ScreenCapture,
        step_index: int,
        history: tuple[StepHistoryEntry, ...],
    ) -> StepProposal:
        assert cmd == "Open Notepad and type hello"
        phases.append(f"reason:{step_index}")
        observed_histories.append(tuple(history))
        if step_index == 0:
            return StepProposal(
                done=False,
                action="open_app",
                target=ActionTarget(label="Notepad", app_name="notepad.exe"),
                reasoning="Notepad is not open yet; launch notepad.exe.",
                risk_level="low",
            )
        if step_index == 1:
            return StepProposal(
                done=False,
                action="type",
                target=ActionTarget(label="Notepad text editor", x=640, y=360, text="hello"),
                reasoning="Notepad is open and blank; click editor and type hello.",
                risk_level="low",
            )
        return StepProposal(
            done=True,
            action="done",
            target=None,
            reasoning="Notepad is open and displays the requested text.",
            risk_level="low",
        )

    def _confirm(proposal: Any, **_kw: Any) -> bool:
        phases.append(f"approve:{proposal.action}")
        return True

    executed_actions: list[str] = []

    def _execute(proposal: Any, **_kw: Any) -> None:
        phases.append(f"act:{proposal.action}")
        executed_actions.append(proposal.action)

    def _verify(before: ScreenCapture, after: ScreenCapture) -> bool:
        changed = verify_screen_changed(before, after)
        phases.append(f"verify:{changed}")
        return changed

    log_file = tmp_path / "actions.jsonl"
    result = run_command_loop(
        "Open Notepad and type hello",
        capture_fn=_capture,
        propose_fn=_propose,
        confirm_fn=_confirm,
        execute_fn=_execute,
        verify_fn=_verify,
        verify_delay_s=0.0,
        sleep_fn=lambda _s: None,
        output_stream=io.StringIO(),
        error_stream=io.StringIO(),
        log_path=log_file,
        run_id="run-stage2-happy",
    )

    assert result.exit_code == 0
    assert result.final_status == "completed"
    assert result.run_id == "run-stage2-happy"
    assert len(result.steps) == 3
    assert result.ttfa_ms is not None and result.ttfa_ms >= 0.0
    assert executed_actions == ["open_app", "type"]

    # Confirm strict Observe -> Reason -> Approve -> Act -> Verify ordering per step,
    # and no approval/execution once step 2 returns `done=True`.
    assert phases == [
        "capture:0",
        "reason:0",
        "approve:open_app",
        "act:open_app",
        "capture:1",
        "verify:True",
        "capture:2",
        "reason:1",
        "approve:type",
        "act:type",
        "capture:3",
        "verify:True",
        "capture:4",
        "reason:2",
    ]

    # Step history passed to Reason must summarize prior steps without leaking raw typed text.
    assert len(observed_histories[0]) == 0
    assert len(observed_histories[1]) == 1
    assert observed_histories[1][0].action == "open_app"
    assert observed_histories[1][0].screen_changed is True
    assert len(observed_histories[2]) == 2
    assert observed_histories[2][1].action == "type"
    assert "5 chars" in observed_histories[2][1].target_summary
    assert "hello" not in observed_histories[2][1].target_summary

    # Verify JSONL audit records track run_id, step_index, ttfa_ms, step_latency_ms, final_status.
    raw_log = log_file.read_text(encoding="utf-8")
    assert "hello" not in raw_log
    records = [json.loads(line) for line in raw_log.splitlines()]
    assert len(records) == 3

    for idx, rec in enumerate(records):
        assert rec["run_id"] == "run-stage2-happy"
        assert rec["step_index"] == idx
        assert isinstance(rec["ttfa_ms"], float) and rec["ttfa_ms"] >= 0.0
        assert isinstance(rec["step_latency_ms"], float) and rec["step_latency_ms"] >= 0.0

    assert records[0]["execution_status"] == "executed"
    assert records[0]["final_status"] is None
    assert records[0]["screen_changed"] is True

    assert records[1]["execution_status"] == "executed"
    assert records[1]["final_status"] is None
    assert records[1]["screen_changed"] is True
    assert records[1]["proposed_action"]["target"]["text"] == "<redacted:5_chars>"

    assert records[2]["execution_status"] == "done"
    assert records[2]["approved"] is False
    assert records[2]["final_status"] == "completed"
    assert records[2]["proposed_action"]["done"] is True


def test_max_steps_guardrail_cleanly_terminates_mocked_infinite_loop(tmp_path: Path) -> None:
    """Verify hard `max_steps` cap (default 10) terminates a non-converging infinite loop."""
    counter = 0

    def _changing_capture() -> ScreenCapture:
        nonlocal counter
        counter += 1
        return _make_screen(f"dynamic_frame_{counter}".encode())

    executed_count = 0

    def _execute(_proposal: Any, **_kw: Any) -> None:
        nonlocal executed_count
        executed_count += 1

    log_file = tmp_path / "max_steps.jsonl"
    err = io.StringIO()

    # Use default max_steps (10) to verify default cap behavior.
    assert DEFAULT_MAX_STEPS == 10
    result = run_command_loop(
        "Scroll forever",
        capture_fn=_changing_capture,
        propose_fn=lambda _cmd, _sc, step_idx, _hist: StepProposal(
            done=False,
            action="press_key",
            target=ActionTarget(label="Scroll down", key="down"),
            reasoning=f"Keep scrolling at step {step_idx}.",
            risk_level="low",
        ),
        confirm_fn=lambda _prop, **_kw: True,
        execute_fn=_execute,
        verify_delay_s=0.0,
        sleep_fn=lambda _s: None,
        output_stream=io.StringIO(),
        error_stream=err,
        log_path=log_file,
    )

    assert result.final_status == "max_steps_exceeded"
    assert result.exit_code == 1
    assert len(result.steps) == 10
    assert executed_count == 10
    assert "max_steps" in err.getvalue()

    records = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
    assert len(records) == 10
    assert all(r["final_status"] is None for r in records[:-1])
    assert records[-1]["step_index"] == 9
    assert records[-1]["execution_status"] == "max_steps_exceeded"
    assert records[-1]["final_status"] == "max_steps_exceeded"


def test_stuck_repeat_action_detector_cleanly_terminates_mocked_infinite_loop(
    tmp_path: Path,
) -> None:
    """Verify loop halts immediately after the same action repeats 3 times without screen change."""
    static_frame = _make_screen(b"frozen_screen")
    executed_count = 0

    def _execute(_proposal: Any, **_kw: Any) -> None:
        nonlocal executed_count
        executed_count += 1

    log_file = tmp_path / "stuck.jsonl"
    err = io.StringIO()

    # Vary `reasoning` and `target.label` each step to prove operational signature matching
    # catches repeated identical clicks even if the model rephrases its commentary.
    result = run_command_loop(
        "Click dead button",
        max_steps=10,
        capture_fn=lambda: static_frame,
        propose_fn=lambda _cmd, _sc, step_idx, _hist: StepProposal(
            done=False,
            action="click",
            target=ActionTarget(label=f"Dead Button attempt {step_idx}", x=320, y=240),
            reasoning=f"Trying click #{step_idx} on unresponsive UI.",
            risk_level="low",
        ),
        confirm_fn=lambda _prop, **_kw: True,
        execute_fn=_execute,
        verify_delay_s=0.0,
        sleep_fn=lambda _s: None,
        output_stream=io.StringIO(),
        error_stream=err,
        log_path=log_file,
    )

    assert result.final_status == "stuck_loop_detected"
    assert result.exit_code == 1
    assert len(result.steps) == 3
    assert executed_count == 3
    assert "3 times without screen change" in err.getvalue()

    records = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
    assert len(records) == 3
    assert [r["step_index"] for r in records] == [0, 1, 2]
    assert records[0]["final_status"] is None
    assert records[1]["final_status"] is None
    assert records[2]["execution_status"] == "stuck_loop_detected"
    assert records[2]["final_status"] == "stuck_loop_detected"
    assert records[2]["screen_changed"] is False


def test_repeated_action_with_screen_changes_does_not_false_trigger_stuck_detector(
    tmp_path: Path,
) -> None:
    """Repeating the same key chord when the screen actually changes each time must NOT halt."""
    frame_counter = 0

    def _capture() -> ScreenCapture:
        nonlocal frame_counter
        frame_counter += 1
        return _make_screen(f"scrolled_view_{frame_counter}".encode())

    result = run_command_loop(
        "Page down four times",
        max_steps=10,
        capture_fn=_capture,
        propose_fn=lambda _cmd, _sc, step_idx, _hist: (
            StepProposal(
                done=False,
                action="press_key",
                target=ActionTarget(label="Document", key="page_down"),
                reasoning="Scroll next page.",
                risk_level="low",
            )
            if step_idx < 4
            else StepProposal(
                done=True,
                action="done",
                target=None,
                reasoning="Reached bottom of document.",
                risk_level="low",
            )
        ),
        confirm_fn=lambda _prop, **_kw: True,
        execute_fn=lambda _prop, **_kw: None,
        verify_delay_s=0.0,
        sleep_fn=lambda _s: None,
        output_stream=io.StringIO(),
        error_stream=io.StringIO(),
        log_path=tmp_path / "scroll_ok.jsonl",
    )

    assert result.final_status == "completed"
    assert result.exit_code == 0
    assert len(result.steps) == 5


def test_per_step_api_timeout_and_exponential_backoff_retry_recovers(tmp_path: Path) -> None:
    """Verify hanging/timed-out API attempts trigger exponential backoff and recover cleanly."""
    attempts = 0
    backoff_sleeps: list[float] = []

    def _flaky_propose(
        _cmd: str,
        _sc: ScreenCapture,
        _step_idx: int,
        _hist: tuple[StepHistoryEntry, ...],
    ) -> StepProposal:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            # Exceed the 0.04s per-step timeout via real wall-clock hang.
            time.sleep(0.20)
        if attempts == 2:
            raise ConnectionError("Transient socket reset")
        return StepProposal(
            done=True,
            action="done",
            target=None,
            reasoning="Recovered on attempt 3.",
            risk_level="low",
        )

    result = run_command_loop(
        "Check Notepad",
        step_timeout_s=0.04,
        max_api_retries=2,
        retry_backoff_s=0.25,
        verify_delay_s=0.0,
        capture_fn=lambda: _make_screen(b"ready"),
        propose_fn=_flaky_propose,
        confirm_fn=lambda _prop, **_kw: True,
        execute_fn=lambda _prop, **_kw: None,
        sleep_fn=lambda delay: backoff_sleeps.append(delay),
        output_stream=io.StringIO(),
        error_stream=io.StringIO(),
        log_path=tmp_path / "retry_ok.jsonl",
    )

    assert attempts == 3
    assert backoff_sleeps == [0.25, 0.5]
    assert result.final_status == "completed"
    assert result.exit_code == 0


def test_per_step_api_timeout_exhaustion_fails_closed(tmp_path: Path) -> None:
    """Verify persistent API timeouts exhaust retries with backoff and fail closed."""
    attempts = 0
    backoff_sleeps: list[float] = []
    executed: list[Any] = []

    def _always_timeout(**_kwargs: Any) -> Any:
        nonlocal attempts
        attempts += 1
        raise TimeoutError("Upstream deadline exceeded")

    fake_client = SimpleNamespace(models=SimpleNamespace(generate_content=_always_timeout))

    with pytest.raises(StepTimeoutError):
        propose_next_action(
            "Open Notepad",
            _make_screen(b"desktop"),
            client=fake_client,
            model="gemini-2.5-flash",
            timeout_s=0.5,
            max_retries=2,
            backoff_base_s=0.3,
            sleep_fn=lambda d: backoff_sleeps.append(d),
        )

    assert attempts == 3
    assert backoff_sleeps == [0.3, 0.6]

    # Also verify loop records `proposal_failed` and executes zero actions when retries exhaust.
    log_file = tmp_path / "timeout_exhausted.jsonl"
    loop_sleeps: list[float] = []
    result = run_command_loop(
        "Open Notepad",
        step_timeout_s=0.5,
        max_api_retries=2,
        retry_backoff_s=0.1,
        capture_fn=lambda: _make_screen(b"desktop"),
        propose_fn=lambda cmd, sc, idx, hist: propose_next_action(
            cmd,
            sc,
            step_index=idx,
            history=hist,
            client=fake_client,
            model="gemini-2.5-flash",
            timeout_s=0.5,
            max_retries=0,
        ),
        execute_fn=lambda prop, **_kw: executed.append(prop),
        sleep_fn=lambda d: loop_sleeps.append(d),
        output_stream=io.StringIO(),
        error_stream=io.StringIO(),
        log_path=log_file,
    )

    assert executed == []
    assert loop_sleeps == [0.1, 0.2]
    assert result.final_status == "proposal_failed"
    assert result.exit_code == 1
    assert result.ttfa_ms is None
    record = json.loads(log_file.read_text(encoding="utf-8").strip())
    assert record["final_status"] == "proposal_failed"
    assert record["ttfa_ms"] is None


@pytest.mark.parametrize(
    "invalid_payload",
    [
        {"done": True, "action": "open_app", "target": {"label": "Notepad", "app_name": "notepad.exe"}, "reasoning": "Mismatch", "risk_level": "low"},
        {"done": False, "action": "done", "target": None, "reasoning": "Mismatch", "risk_level": "low"},
        {"done": False, "action": "click", "target": None, "reasoning": "Missing target", "risk_level": "low"},
        {"done": False, "action": "type", "target": {"label": "Editor", "text": ""}, "reasoning": "Empty text", "risk_level": "low"},
    ],
)
def test_step_proposal_schema_rejects_inconsistent_done_and_action(
    invalid_payload: dict[str, Any],
) -> None:
    with pytest.raises(ValidationError):
        StepProposal.model_validate(invalid_payload)

    # Non-retryable schema failures must fail immediately without sleeping/retrying.
    calls = 0
    sleeps: list[float] = []

    def _bad_gen(**_kw: Any) -> Any:
        nonlocal calls
        calls += 1
        return SimpleNamespace(text=json.dumps(invalid_payload), parsed=None)

    fake_client = SimpleNamespace(models=SimpleNamespace(generate_content=_bad_gen))
    with pytest.raises(ProposalError):
        propose_next_action(
            "Open Notepad",
            _make_screen(b"desktop"),
            client=fake_client,
            model="gemini-2.5-flash",
            max_retries=3,
            sleep_fn=lambda d: sleeps.append(d),
        )
    assert calls == 1
    assert sleeps == []


def test_user_denial_and_policy_block_mid_loop_halt_cleanly(tmp_path: Path) -> None:
    """Verify denying step 1 after approving step 0 halts without executing step 1."""
    frames = iter(
        [
            _make_screen(b"s0"),
            _make_screen(b"s1"),
            _make_screen(b"s1"),
        ]
    )
    executed: list[str] = []
    answers = iter(["y", "n"])
    log_file = tmp_path / "mid_deny.jsonl"

    result = run_command_loop(
        "Open Notepad and type secret",
        capture_fn=lambda: next(frames),
        propose_fn=lambda _cmd, _sc, idx, _hist: (
            StepProposal(
                done=False,
                action="open_app",
                target=ActionTarget(label="Notepad", app_name="notepad.exe"),
                reasoning="Open Notepad.",
                risk_level="low",
            )
            if idx == 0
            else StepProposal(
                done=False,
                action="type",
                target=ActionTarget(label="Editor", x=200, y=200, text="hello"),
                reasoning="Type hello.",
                risk_level="low",
            )
        ),
        execute_fn=lambda prop, **_kw: executed.append(prop.action),
        input_fn=lambda _prompt: next(answers),
        verify_delay_s=0.0,
        sleep_fn=lambda _s: None,
        output_stream=io.StringIO(),
        error_stream=io.StringIO(),
        log_path=log_file,
    )

    assert executed == ["open_app"]
    assert result.final_status == "denied"
    assert result.exit_code == 0
    assert result.ttfa_ms is not None
    records = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
    assert len(records) == 2
    assert records[0]["final_status"] is None
    assert records[1]["execution_status"] == "denied"
    assert records[1]["final_status"] == "denied"
    assert records[1]["ttfa_ms"] == records[0]["ttfa_ms"]


def test_cli_main_runs_stage2_closed_loop_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify `python -m sayrun` executes the multi-step Stage 2 closed loop by default."""
    import sayrun.cli as cli_mod

    frames = iter(
        [
            _make_screen(b"desktop"),
            _make_screen(b"notepad"),
            _make_screen(b"notepad"),
            _make_screen(b"notepad_hello"),
            _make_screen(b"notepad_hello"),
        ]
    )
    executed: list[str] = []

    def _fake_next(
        _cmd: str,
        _sc: ScreenCapture,
        *,
        step_index: int = 0,
        **_kwargs: Any,
    ) -> StepProposal:
        if step_index == 0:
            return StepProposal(
                done=False,
                action="open_app",
                target=ActionTarget(label="Notepad", app_name="notepad.exe"),
                reasoning="Launch Notepad.",
                risk_level="low",
            )
        if step_index == 1:
            return StepProposal(
                done=False,
                action="type",
                target=ActionTarget(label="Notepad editor", x=400, y=300, text="hello"),
                reasoning="Type hello.",
                risk_level="low",
            )
        return StepProposal(
            done=True,
            action="done",
            target=None,
            reasoning="Complete.",
            risk_level="low",
        )

    monkeypatch.setattr(cli_mod, "capture_downscaled_screenshot", lambda: next(frames))
    monkeypatch.setattr(cli_mod, "propose_next_action", _fake_next)
    monkeypatch.setattr(
        cli_mod,
        "execute_approved_action",
        lambda prop, **_kw: executed.append(prop.action),
    )

    log_file = tmp_path / "cli_stage2.jsonl"
    out = io.StringIO()
    err = io.StringIO()
    exit_code = main(
        ["Open Notepad and type hello", "--max-steps", "6", "--log-path", str(log_file)],
        input_fn=lambda _prompt: "y",
        output_stream=out,
        error_stream=err,
    )

    assert exit_code == 0
    assert executed == ["open_app", "type"]
    records = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
    assert len(records) == 3
    assert records[-1]["final_status"] == "completed"


def test_verify_screen_changed_detects_small_typed_text_and_ignores_identical_jpegs() -> None:
    """Verify perceptual JPEG diff detects small typed text ('hello') on 1280x720 canvas."""
    from PIL import Image

    if isinstance(getattr(Image, "new", None), MagicMock) or not hasattr(Image, "new"):
        pytest.skip("Pillow not installed in bare environment")

    from PIL import ImageDraw

    blank = Image.new("RGB", (1280, 720), color=(255, 255, 255))
    buf_blank = io.BytesIO()
    blank.save(buf_blank, format="JPEG", quality=80)
    sc_blank_a = ScreenCapture(buf_blank.getvalue(), 1280, 720, 0, 0, 1920, 1080)
    sc_blank_b = ScreenCapture(buf_blank.getvalue(), 1280, 720, 0, 0, 1920, 1080)
    assert verify_screen_changed(sc_blank_a, sc_blank_b) is False

    typed = blank.copy()
    draw = ImageDraw.Draw(typed)
    draw.text((120, 160), "hello", fill=(0, 0, 0))
    buf_typed = io.BytesIO()
    typed.save(buf_typed, format="JPEG", quality=80)
    sc_typed = ScreenCapture(buf_typed.getvalue(), 1280, 720, 0, 0, 1920, 1080)
    assert verify_screen_changed(sc_blank_a, sc_typed) is True

