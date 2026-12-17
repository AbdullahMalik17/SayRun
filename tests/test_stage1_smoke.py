"""Stage 1 smoke, schema, confirmation-wall, policy, and end-to-end CLI tests."""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

# Ensure `src/` is importable even when running `pytest` without installing `pyproject.toml`.
_SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))


def _install_optional_runtime_stubs_if_missing() -> None:
    """Allow unit/smoke tests to run in bare CI environments that only install ruff + pytest."""
    try:
        import mss as _mss  # noqa: F401
    except ImportError:
        fake_mss_ctor = MagicMock()
        fake_mss = SimpleNamespace(MSS=fake_mss_ctor, mss=fake_mss_ctor)
        sys.modules["mss"] = fake_mss  # type: ignore[assignment]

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
        sys.modules["pynput.keyboard"] = SimpleNamespace(  # type: ignore[assignment]
            Controller=MagicMock,
            Key=key_ns,
        )
        sys.modules["pynput.mouse"] = SimpleNamespace(  # type: ignore[assignment]
            Button=button_ns,
            Controller=MagicMock,
        )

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

from sayrun.adapters.executor import (
    ApprovedExecutionToken,
    execute_approved_action,
)
from sayrun.adapters.gemini import propose_single_action
from sayrun.adapters.screenshot import capture_downscaled_screenshot
from sayrun.cli import main
from sayrun.core.runner import run_single_command
from sayrun.core.schemas import ActionTarget, ProposedAction, ScreenCapture
from sayrun.safety.confirmation import evaluate_policy, request_user_confirmation


def _fake_screenshot() -> ScreenCapture:
    return ScreenCapture(
        jpeg_bytes=b"\xff\xd8\xff\xe0fake-jpeg-bytes\xff\xd9",
        image_width=1280,
        image_height=720,
        origin_left=0,
        origin_top=0,
        physical_width=2560,
        physical_height=1440,
    )


def _open_notepad_proposal() -> ProposedAction:
    return ProposedAction(
        action="open_app",
        target=ActionTarget(label="Notepad", app_name="notepad.exe"),
        reasoning="User asked to open Notepad.",
        risk_level="low",
    )


@pytest.mark.parametrize(
    "raw_input,expected",
    [
        ("y", True),
        ("Y", True),
        ("  y  ", True),
        ("n", False),
        ("N", False),
        ("", False),
        ("   ", False),
        ("yes", False),
        ("true", False),
        ("1", False),
        ("y please", False),
    ],
)
def test_confirmation_wall_requires_strict_explicit_y(raw_input: str, expected: bool) -> None:
    proposal = _open_notepad_proposal()
    out = io.StringIO()
    approved = request_user_confirmation(
        proposal,
        input_fn=lambda _prompt: raw_input,
        output_stream=out,
    )
    assert approved is expected
    rendered = out.getvalue()
    assert "open_app" in rendered
    assert "notepad.exe" in rendered
    assert "LOW" in rendered


@pytest.mark.parametrize("exc_type", [EOFError, KeyboardInterrupt])
def test_confirmation_wall_denies_on_eof_or_keyboard_interrupt(
    exc_type: type[BaseException],
) -> None:
    proposal = _open_notepad_proposal()
    out = io.StringIO()

    def _raise(_prompt: str) -> str:
        raise exc_type()

    assert request_user_confirmation(proposal, input_fn=_raise, output_stream=out) is False
    assert "DENY" in out.getvalue()


def test_zero_actions_execute_when_denied_or_unapproved(tmp_path: Path) -> None:
    executed_calls: list[ProposedAction] = []
    log_file = tmp_path / "actions.jsonl"

    for answer in ["n", "", "yes", "invalid"]:
        result = run_single_command(
            "Open Notepad",
            capture_fn=_fake_screenshot,
            propose_fn=lambda _cmd, _sc: _open_notepad_proposal(),
            execute_fn=lambda prop, **_kw: executed_calls.append(prop),
            input_fn=lambda _prompt, ans=answer: ans,
            output_stream=io.StringIO(),
            error_stream=io.StringIO(),
            log_path=log_file,
        )
        assert result.approved is False
        assert result.execution_status == "denied"

    assert executed_calls == []

    # Direct executor call without ApprovedExecutionToken(approved=True) must fail closed.
    with pytest.raises(PermissionError):
        execute_approved_action(
            _open_notepad_proposal(),
            token=ApprovedExecutionToken(approved=False),
            popen_fn=MagicMock(),
        )


@pytest.mark.parametrize(
    "bad_response_text",
    [
        "",
        "not json at all",
        "[]",
        json.dumps(
            {
                "action": "run_shell",
                "target": {"label": "cmd", "app_name": "cmd.exe"},
                "reasoning": "Run arbitrary command",
                "risk_level": "high",
            }
        ),
        json.dumps(
            {
                "action": "click",
                "target": {"label": "Submit button"},
                "reasoning": "Missing x and y coordinates",
                "risk_level": "medium",
            }
        ),
        json.dumps(
            {
                "action": "click",
                "target": {"label": "Offscreen", "x": 5000, "y": 200},
                "reasoning": "Coordinates exceed 1280x720 screenshot",
                "risk_level": "low",
            }
        ),
        json.dumps(
            {
                "action": "open_app",
                "target": {"label": "Notepad", "app_name": "notepad.exe"},
                "reasoning": "Extra injected field must fail",
                "risk_level": "low",
                "bypass_confirmation": True,
            }
        ),
    ],
)
def test_malformed_or_out_of_schema_gemini_output_fails_closed(
    bad_response_text: str, tmp_path: Path
) -> None:
    fake_client = SimpleNamespace(
        models=SimpleNamespace(
            generate_content=lambda **_kw: SimpleNamespace(text=bad_response_text, parsed=None)
        )
    )
    executed: list[Any] = []
    log_file = tmp_path / "actions.jsonl"

    result = run_single_command(
        "Open Notepad",
        capture_fn=_fake_screenshot,
        propose_fn=lambda cmd, sc: propose_single_action(
            cmd, sc, client=fake_client, model="gemini-2.5-flash"
        ),
        execute_fn=lambda prop, **_kw: executed.append(prop),
        input_fn=lambda _p: "y",
        output_stream=io.StringIO(),
        error_stream=io.StringIO(),
        log_path=log_file,
    )

    assert executed == []
    assert result.approved is False
    assert result.execution_status == "proposal_failed"
    assert result.exit_code == 1

    records = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
    assert len(records) == 1
    assert records[0]["approved"] is False
    assert records[0]["execution_status"] == "proposal_failed"
    assert records[0]["proposed_action"] is None
    assert isinstance(records[0]["command_to_proposal_ms"], float)


def test_open_notepad_flow_approves_launches_without_shell_and_logs_latency(
    tmp_path: Path,
) -> None:
    valid_json = json.dumps(
        {
            "action": "open_app",
            "target": {"label": "Notepad", "app_name": "notepad.exe"},
            "reasoning": "Launch Windows Notepad as requested.",
            "risk_level": "low",
        }
    )
    fake_client = SimpleNamespace(
        models=SimpleNamespace(
            generate_content=lambda **_kw: SimpleNamespace(text=valid_json, parsed=None)
        )
    )
    popen_calls: list[tuple[Any, dict[str, Any]]] = []

    def _fake_popen(args: Any, **kwargs: Any) -> MagicMock:
        popen_calls.append((args, kwargs))
        return MagicMock()

    log_file = tmp_path / "actions.jsonl"
    out = io.StringIO()
    err = io.StringIO()

    result = run_single_command(
        "Open Notepad",
        capture_fn=_fake_screenshot,
        propose_fn=lambda cmd, sc: propose_single_action(
            cmd, sc, client=fake_client, model="gemini-2.5-flash"
        ),
        execute_fn=lambda prop, **kw: execute_approved_action(
            prop, popen_fn=_fake_popen, **kw
        ),
        input_fn=lambda _prompt: "y",
        output_stream=out,
        error_stream=err,
        log_path=log_file,
    )

    assert result.exit_code == 0
    assert result.approved is True
    assert result.execution_status == "executed"
    assert err.getvalue() == ""

    # Verify subprocess.Popen called once with list argv and shell=False.
    assert len(popen_calls) == 1
    popen_args, popen_kwargs = popen_calls[0]
    assert isinstance(popen_args, list)
    assert len(popen_args) == 1
    assert Path(popen_args[0]).name.lower() == "notepad.exe"
    assert popen_kwargs.get("shell") is False

    # Verify JSONL audit record fields.
    lines = log_file.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert "timestamp" in record
    assert record["approved"] is True
    assert record["execution_status"] == "executed"
    assert isinstance(record["command_to_proposal_ms"], (int, float))
    assert record["command_to_proposal_ms"] >= 0.0
    assert record["proposed_action"]["action"] == "open_app"
    assert record["proposed_action"]["target"]["app_name"] == "notepad.exe"


def test_disallowed_app_and_password_field_are_blocked_by_local_policy(
    tmp_path: Path,
) -> None:
    disallowed_app = ProposedAction(
        action="open_app",
        target=ActionTarget(label="PowerShell", app_name="powershell.exe"),
        reasoning="Attempt to launch unapproved shell.",
        risk_level="high",
    )
    assert evaluate_policy(disallowed_app).allowed is False

    password_type = ProposedAction(
        action="type",
        target=ActionTarget(label="Account Password Input", text="hunter2"),
        reasoning="Attempt to type into password field.",
        risk_level="high",
    )
    assert evaluate_policy(password_type).allowed is False

    executed: list[Any] = []
    log_file = tmp_path / "actions.jsonl"
    result = run_single_command(
        "Type into password field",
        capture_fn=_fake_screenshot,
        propose_fn=lambda _cmd, _sc: password_type,
        execute_fn=lambda prop, **_kw: executed.append(prop),
        input_fn=lambda _p: "y",
        output_stream=io.StringIO(),
        error_stream=io.StringIO(),
        log_path=log_file,
    )
    assert executed == []
    assert result.approved is False
    assert result.execution_status == "blocked_by_policy"

    # Verify typed text is redacted in JSONL logs.
    logged_raw = log_file.read_text(encoding="utf-8")
    assert "hunter2" not in logged_raw
    record = json.loads(logged_raw.strip())
    assert record["proposed_action"]["target"]["text"] == "<redacted:7_chars>"


def test_pynput_click_type_and_press_key_coordinate_scaling() -> None:
    screenshot = _fake_screenshot()  # 1280x720 downscaled from 2560x1440 (2x scale)
    fake_mouse = MagicMock()
    fake_kb = MagicMock()
    token = ApprovedExecutionToken(approved=True)

    click_action = ProposedAction(
        action="click",
        target=ActionTarget(label="File Menu", x=100, y=50),
        reasoning="Click File menu.",
        risk_level="low",
    )
    execute_approved_action(
        click_action,
        token=token,
        screenshot=screenshot,
        mouse=fake_mouse,
        keyboard=fake_kb,
    )
    assert fake_mouse.position == (200, 100)
    fake_mouse.click.assert_called_once()

    type_action = ProposedAction(
        action="type",
        target=ActionTarget(label="Editor area", text="hello"),
        reasoning="Type hello into active editor.",
        risk_level="low",
    )
    execute_approved_action(
        type_action,
        token=token,
        screenshot=screenshot,
        mouse=fake_mouse,
        keyboard=fake_kb,
    )
    fake_kb.type.assert_called_once_with("hello")

    chord_action = ProposedAction(
        action="press_key",
        target=ActionTarget(label="Save shortcut", key="ctrl+s"),
        reasoning="Press Ctrl+S.",
        risk_level="medium",
    )
    execute_approved_action(
        chord_action,
        token=token,
        screenshot=screenshot,
        mouse=fake_mouse,
        keyboard=fake_kb,
    )
    assert fake_kb.press.call_count == 2
    assert fake_kb.release.call_count == 2


def test_cli_main_prompts_when_no_positional_command_and_handles_eof() -> None:
    out = io.StringIO()
    err = io.StringIO()

    def _eof(_prompt: str) -> str:
        raise EOFError()

    code = main([], input_fn=_eof, output_stream=out, error_stream=err)
    assert code == 1
    assert "Cancelled" in out.getvalue()


def test_cli_main_open_notepad_end_to_end_approved_and_denied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise `sayrun.cli.main` end-to-end with 'Open Notepad' for both `y` and `n`."""
    import sayrun.cli as cli_mod

    valid_json = json.dumps(
        {
            "action": "open_app",
            "target": {"label": "Notepad", "app_name": "notepad.exe"},
            "reasoning": "Open Windows Notepad for the user.",
            "risk_level": "low",
        }
    )
    fake_client = SimpleNamespace(
        models=SimpleNamespace(
            generate_content=lambda **_kw: SimpleNamespace(text=valid_json, parsed=None)
        )
    )
    popen_calls: list[tuple[Any, dict[str, Any]]] = []

    def _fake_popen(args: Any, **kwargs: Any) -> MagicMock:
        popen_calls.append((args, kwargs))
        return MagicMock()

    monkeypatch.setattr(cli_mod, "capture_downscaled_screenshot", _fake_screenshot)
    monkeypatch.setattr(
        cli_mod,
        "propose_single_action",
        lambda cmd, sc, model=None: propose_single_action(
            cmd, sc, client=fake_client, model=model or "gemini-2.5-flash"
        ),
    )
    monkeypatch.setattr(
        cli_mod,
        "execute_approved_action",
        lambda prop, **kw: execute_approved_action(prop, popen_fn=_fake_popen, **kw),
    )

    log_file = tmp_path / "logs" / "actions.jsonl"

    # 1. User denies with empty input -> must NOT launch Notepad
    out_deny = io.StringIO()
    err_deny = io.StringIO()
    code_deny = main(
        ["Open Notepad", "--log-path", str(log_file)],
        input_fn=lambda _prompt: "",
        output_stream=out_deny,
        error_stream=err_deny,
    )
    assert code_deny == 0
    assert popen_calls == []
    assert "DENIED" in out_deny.getvalue()

    # 2. User approves with explicit 'y' -> launches Notepad once and logs latency
    out_ok = io.StringIO()
    err_ok = io.StringIO()
    code_ok = main(
        ["Open Notepad", "--log-path", str(log_file)],
        input_fn=lambda _prompt: "y",
        output_stream=out_ok,
        error_stream=err_ok,
    )
    assert code_ok == 0
    assert len(popen_calls) == 1
    argv, kwargs = popen_calls[0]
    assert isinstance(argv, list)
    assert Path(argv[0]).name.lower() == "notepad.exe"
    assert kwargs.get("shell") is False

    records = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
    assert len(records) == 2
    assert records[0]["approved"] is False
    assert records[0]["execution_status"] == "denied"
    assert records[1]["approved"] is True
    assert records[1]["execution_status"] == "executed"
    assert records[1]["proposed_action"]["action"] == "open_app"
    assert isinstance(records[1]["command_to_proposal_ms"], float)


def test_live_screenshot_capture_downscales_and_produces_jpeg_if_deps_present() -> None:
    try:
        import mss as real_mss
        from PIL import Image
    except ImportError:
        pytest.skip("Optional Windows screenshot packages not installed")

    if isinstance(getattr(real_mss, "mss", None), MagicMock):
        pytest.skip("Using stubbed mss in bare CI environment")

    capture = capture_downscaled_screenshot(max_dimension=800)
    assert capture.jpeg_bytes.startswith(b"\xff\xd8")
    assert max(capture.image_width, capture.image_height) <= 800
    assert capture.physical_width >= capture.image_width
    assert capture.physical_height >= capture.image_height
    decoded = Image.open(io.BytesIO(capture.jpeg_bytes))
    assert decoded.size == (capture.image_width, capture.image_height)
