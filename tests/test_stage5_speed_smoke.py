"""Stage 5 smoke & latency tests: UIA-first perception, change-driven vision,
event-driven waits, local fast-path routing, concurrent asyncio pipeline, and
10/10 reliability benchmark.
"""

from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from sayrun.adapters.executor import ApprovedExecutionToken, execute_approved_action
from sayrun.adapters.screenshot import (
    FALLBACK_MAX_DIMENSION,
    ChangeDrivenVision,
    compute_frame_diff_ratio,
    encode_downscaled_image,
)
from sayrun.adapters.uia import (
    UIAFirstObserver,
    UIElementRef,
    UITreeSnapshot,
    find_uia_element,
    focus_or_click_uia_element,
    format_uia_tree_for_prompt,
    read_active_window_uia_tree,
)
from sayrun.core.fast_path import execute_fast_path, route_local_fast_path
from sayrun.core.pipeline import ConcurrentPipeline
from sayrun.core.runner import run_command_loop
from sayrun.core.schemas import (
    ActionTarget,
    ProposedAction,
    ScreenCapture,
    StepProposal,
)
from sayrun.core.waits import (
    async_wait_until,
    wait_for_focus_change,
    wait_for_uia_element,
    wait_for_window_created,
    wait_until,
)
from sayrun.safety.password_guard import FocusedElementInfo, PasswordFieldBlockedError


class _FakeMouse:
    def __init__(self) -> None:
        self.position = (0, 0)
        self.clicks: list[tuple[int, int]] = []

    def click(self, _button: object, _count: int) -> None:
        self.clicks.append(self.position)


class _FakeKeyboard:
    def __init__(self) -> None:
        self.typed: list[str] = []
        self.keys: list[object] = []

    def type(self, text: str) -> None:
        self.typed.append(text)

    def press(self, key: object) -> None:
        self.keys.append(key)

    def release(self, _key: object) -> None:
        pass


def _sample_tree() -> UITreeSnapshot:
    return UITreeSnapshot(
        hwnd=1001,
        window_title="Untitled - Notepad",
        window_class="Notepad",
        elements=(
            UIElementRef(
                automation_id="RichEditText",
                name="Text editor",
                control_type="Document",
                control_type_id=50030,
                bounding_box=(100, 120, 900, 620),
                is_password=False,
                hwnd=1001,
            ),
            UIElementRef(
                automation_id="btnSave",
                name="Save",
                control_type="Button",
                control_type_id=50000,
                bounding_box=(10, 10, 90, 40),
                is_password=False,
                hwnd=1001,
            ),
            UIElementRef(
                automation_id="txtPassword",
                name="Enter password",
                control_type="Edit",
                control_type_id=50004,
                bounding_box=(200, 200, 400, 230),
                is_password=True,
                hwnd=1001,
            ),
        ),
        source="uia",
    )


def _make_image(color: tuple[int, int, int], *, size: tuple[int, int] = (1920, 1080), text: str = "") -> Image.Image:
    img = Image.new("RGB", size, color)
    if text:
        draw = ImageDraw.Draw(img)
        draw.rectangle((100, 100, 420, 220), fill=(20, 20, 20))
        draw.text((120, 130), text, fill=(255, 255, 255))
    return img


# ---------------------------------------------------------------------------
# 1. Windows UIA Tree-First Perception
# ---------------------------------------------------------------------------

def test_uia_find_element_priority_and_prompt_redaction() -> None:
    tree = _sample_tree()
    by_id = find_uia_element(tree, automation_id="RichEditText")
    assert by_id is not None and by_id.center == (500, 370)

    by_name = find_uia_element(tree, name="save", control_type="Button")
    assert by_name is not None and by_name.automation_id == "btnSave"

    by_substr = find_uia_element(tree, name="editor")
    assert by_substr is not None and by_substr.automation_id == "RichEditText"

    prompt_text = format_uia_tree_for_prompt(tree)
    assert "RichEditText" in prompt_text
    assert "REDACTED_PASSWORD_FIELD" in prompt_text
    assert "Enter password" not in prompt_text
    assert "txtPassword" not in prompt_text


def test_uia_first_observer_uses_tree_before_screenshot_fallback() -> None:
    tree = _sample_tree()
    fallback_calls = 0

    def _screenshot() -> ScreenCapture:
        nonlocal fallback_calls
        fallback_calls += 1
        return encode_downscaled_image(_make_image((255, 255, 255)))

    observer = UIAFirstObserver(tree_reader_fn=lambda: tree, screenshot_fn=_screenshot)

    hit = observer.observe(automation_id="RichEditText")
    assert not hit.used_screenshot_fallback
    assert hit.target_element is not None
    assert hit.screenshot is None
    assert fallback_calls == 0

    miss = observer.observe(automation_id="nonexistent_button")
    assert miss.used_screenshot_fallback
    assert miss.target_element is None
    assert miss.screenshot is not None
    assert fallback_calls == 1


def test_focus_or_click_uia_element_clicks_center_and_blocks_password() -> None:
    tree = _sample_tree()
    editor = find_uia_element(tree, automation_id="RichEditText")
    pw = find_uia_element(tree, automation_id="txtPassword")
    assert editor is not None and pw is not None

    mouse = _FakeMouse()
    cx, cy = focus_or_click_uia_element(editor, mouse=mouse)
    assert (cx, cy) == (500, 370)
    assert mouse.clicks == [(500, 370)]

    with pytest.raises(PasswordFieldBlockedError):
        focus_or_click_uia_element(pw, mouse=mouse)
    # No click performed on password element.
    assert mouse.clicks == [(500, 370)]


def test_execute_approved_action_supports_uia_element_ref() -> None:
    editor = UIElementRef(
        automation_id="RichEditText",
        name="Text editor",
        control_type="Document",
        control_type_id=50030,
        bounding_box=(200, 100, 600, 300),
        is_password=False,
    )
    mouse = _FakeMouse()
    kb = _FakeKeyboard()
    proposal = ProposedAction(
        action="type",
        target=ActionTarget(label="Notepad editor", text="hello"),
        reasoning="Type via UIA ref.",
        risk_level="low",
    )
    execute_approved_action(
        proposal,
        token=ApprovedExecutionToken(approved=True),
        element_ref=editor,
        mouse=mouse,
        keyboard=kb,
        focus_inspector_fn=lambda: FocusedElementInfo(name="Text editor", is_password=False),
    )
    assert mouse.clicks == [(400, 200)]
    assert kb.typed == ["hello"]


def test_real_windows_uia_tree_query_does_not_crash() -> None:
    snapshot = read_active_window_uia_tree(max_elements=16, max_depth=3)
    assert isinstance(snapshot, UITreeSnapshot)
    assert snapshot.source in ("uia", "unavailable", "uia_error")


# ---------------------------------------------------------------------------
# 2. Change-Driven Vision
# ---------------------------------------------------------------------------

def test_change_driven_vision_skips_redundant_frames_and_downscales() -> None:
    img_a = _make_image((240, 240, 240), size=(1920, 1080))
    img_b = _make_image((240, 240, 240), size=(1920, 1080))
    img_c = _make_image((240, 240, 240), size=(1920, 1080), text="hello")
    frames = iter([(img_a, 0, 0), (img_b, 0, 0), (img_c, 0, 0)])

    vision = ChangeDrivenVision(grab_fn=lambda: next(frames))

    r1 = vision.capture_if_changed()
    assert r1.changed and not r1.skipped_encode and r1.capture is not None
    assert max(r1.capture.image_width, r1.capture.image_height) <= FALLBACK_MAX_DIMENSION

    r2 = vision.capture_if_changed()
    assert not r2.changed and r2.skipped_encode and r2.capture is None

    r3 = vision.capture_if_changed()
    assert r3.changed and not r3.skipped_encode and r3.capture is not None
    assert vision.frames_skipped == 1
    assert vision.frames_encoded == 2

    assert compute_frame_diff_ratio(img_a, img_b) == 0.0
    assert compute_frame_diff_ratio(img_a, img_c) > 0.01


# ---------------------------------------------------------------------------
# 3. Event-Driven Waits
# ---------------------------------------------------------------------------

def test_event_driven_waits_fast_path_timeout_and_stop_event() -> None:
    met, elapsed_ms = wait_until(lambda: True, timeout_s=1.0)
    assert met is True
    assert elapsed_ms < 25.0

    attempts = 0

    def _eventually_true() -> bool:
        nonlocal attempts
        attempts += 1
        return attempts >= 3

    met2, _ = wait_until(_eventually_true, timeout_s=1.0, poll_interval_s=0.005)
    assert met2 is True and attempts == 3

    stop = threading.Event()
    stop.set()
    met3, stop_elapsed_ms = wait_until(lambda: False, timeout_s=2.0, stop_event=stop)
    assert met3 is False
    assert stop_elapsed_ms < 50.0

    hwnd = wait_for_window_created(lambda: {42}, set(), timeout_s=0.2, poll_interval_s=0.005)
    assert hwnd == 42

    assert wait_for_focus_change(lambda: 42, 42, timeout_s=0.2) is True
    assert wait_for_uia_element(lambda: "found", timeout_s=0.2) == "found"

    async def _run_async() -> bool:
        ok, _ = await async_wait_until(lambda: True, timeout_s=0.2)
        return ok

    assert asyncio.run(_run_async()) is True


# ---------------------------------------------------------------------------
# 4. Local Fast-Path Router
# ---------------------------------------------------------------------------

def test_local_fast_path_routes_safe_commands_and_refuses_risky_ones() -> None:
    p_open = route_local_fast_path("open notepad")
    assert p_open is not None and p_open.matched_rule == "open_notepad"
    assert p_open.steps[0].action == "open_app"
    assert p_open.steps[0].target.app_name == "notepad.exe"

    p_both = route_local_fast_path("Open Notepad and type hello")
    assert p_both is not None and p_both.matched_rule == "open_notepad_and_type"
    assert [s.action for s in p_both.steps] == ["open_app", "type"]
    assert p_both.steps[1].target.text == "hello"

    p_down = route_local_fast_path("scroll down")
    assert p_down is not None and p_down.steps[0].target.key == "page_down"

    p_up = route_local_fast_path("scroll up")
    assert p_up is not None and p_up.steps[0].target.key == "page_up"

    p_type = route_local_fast_path(
        "type hello world",
        focused_element_fn=lambda: FocusedElementInfo(name="Text editor", is_password=False),
    )
    assert p_type is not None and p_type.matched_rule == "type_focused"

    # Must refuse risky / shell / unknown commands so they fall back to gated model path.
    assert route_local_fast_path("open powershell.exe") is None
    assert route_local_fast_path("delete all files in Downloads") is None
    assert route_local_fast_path("send email to boss") is None
    assert route_local_fast_path("summarize my open PDF document") is None


def test_local_fast_path_hard_blocks_password_field(tmp_path: Path) -> None:
    pw_inspector = lambda: FocusedElementInfo(name="Password", automation_id="txtPassword", is_password=True)
    with pytest.raises(PasswordFieldBlockedError):
        route_local_fast_path("type secret123", focused_element_fn=pw_inspector)

    # Even if a plan is already constructed, execute_fast_path STILL enforces IsPassword block.
    plan = route_local_fast_path("type hello")
    assert plan is not None
    executed: list[ProposedAction] = []
    res = execute_fast_path(
        plan,
        token=ApprovedExecutionToken(approved=True),
        execute_fn=lambda action, **_kw: executed.append(action),
        focus_inspector_fn=pw_inspector,
        log_path=tmp_path / "fast_path.jsonl",
    )
    assert res.status == "blocked_by_policy"
    assert executed == []


# ---------------------------------------------------------------------------
# 5. Concurrent asyncio Pipeline & 10/10 Reliability + Latency Benchmark
# ---------------------------------------------------------------------------

def test_concurrent_pipeline_runs_10_of_10_and_improves_ttfa_and_tpa(tmp_path: Path) -> None:
    log_path = tmp_path / "stage5_bench.jsonl"
    token = ApprovedExecutionToken(approved=True)
    dummy_capture = ScreenCapture(
        jpeg_bytes=b"synthetic-frame",
        image_width=1280,
        image_height=720,
        origin_left=0,
        origin_top=0,
        physical_width=1920,
        physical_height=1080,
    )

    # Baseline Stage 4-style synchronous loop (simulated round-trip + fixed verify sleep).
    baseline_proposals = iter(
        [
            StepProposal(
                done=False,
                action="open_app",
                target=ActionTarget(label="Notepad", app_name="notepad.exe"),
                reasoning="Open Notepad.",
                risk_level="low",
            ),
            StepProposal(
                done=False,
                action="type",
                target=ActionTarget(label="Notepad editor", text="hello"),
                reasoning="Type hello.",
                risk_level="low",
            ),
            StepProposal(
                done=True,
                action="done",
                target=None,
                reasoning="Done.",
                risk_level="low",
            ),
        ]
    )

    def _baseline_propose(_cmd: str, _sc: ScreenCapture, _idx: int, _hist: object) -> StepProposal:
        time.sleep(0.06)  # simulated Gemini round-trip overhead
        return next(baseline_proposals)

    counter = 0

    def _baseline_capture() -> ScreenCapture:
        nonlocal counter
        counter += 1
        return ScreenCapture(
            jpeg_bytes=f"frame-{counter}".encode(),
            image_width=1280,
            image_height=720,
            origin_left=0,
            origin_top=0,
            physical_width=1920,
            physical_height=1080,
        )

    baseline_res = run_command_loop(
        "Open Notepad and type hello",
        capture_fn=_baseline_capture,
        propose_fn=_baseline_propose,
        confirm_fn=lambda *_a, **_kw: True,
        execute_fn=lambda *_a, **_kw: None,
        verify_fn=lambda a, b: a.jpeg_bytes != b.jpeg_bytes,
        verify_delay_s=0.05,
        log_path=tmp_path / "baseline.jsonl",
    )
    assert baseline_res.final_status == "completed"
    baseline_ttfa = baseline_res.ttfa_ms or 0.0
    baseline_tpa = baseline_res.total_latency_ms / 2.0

    # Stage 5 ConcurrentPipeline running "Open Notepad and type hello" 10/10 times.
    stage5_ttfas: list[float] = []
    stage5_tpas: list[float] = []
    prep_calls = 0

    def _prep(_cmd: str) -> None:
        nonlocal prep_calls
        prep_calls += 1

    async def _run_ten() -> None:
        for run_idx in range(10):
            executed: list[ProposedAction] = []
            audio_q: asyncio.Queue[bytes] = asyncio.Queue()
            audio_q.put_nowait(b"\x00\x00" * 160)
            audio_q.put_nowait(b"\x00\x00" * 160)

            pipeline = ConcurrentPipeline(
                observer=UIAFirstObserver(tree_reader_fn=_sample_tree),
                focus_inspector_fn=lambda: FocusedElementInfo(name="Text editor", is_password=False),
                execute_fn=lambda action, _executed=executed, **_kw: _executed.append(action),
                confirm_fn=lambda _action: True,
                prep_fn=_prep,
                log_path=log_path,
            )
            res = await pipeline.run_command(
                "Open Notepad and type hello",
                token=token,
                audio_queue=audio_q,
                run_id=f"stage5-run-{run_idx}",
            )
            assert res.status == "completed"
            assert res.fast_path_used is True
            assert res.executed_steps == 2
            assert [a.action for a in executed] == ["open_app", "type"]
            assert executed[1].target.text == "hello"
            assert res.audio_chunks_drained == 2
            assert res.prep_steps_run == 1
            assert res.ttfa_ms is not None and res.tpa_ms is not None
            stage5_ttfas.append(res.ttfa_ms)
            stage5_tpas.append(res.tpa_ms)

    asyncio.run(_run_ten())
    avg_stage5_ttfa = sum(stage5_ttfas) / len(stage5_ttfas)
    avg_stage5_tpa = sum(stage5_tpas) / len(stage5_tpas)

    assert prep_calls == 10
    assert avg_stage5_ttfa < baseline_ttfa
    assert avg_stage5_tpa < baseline_tpa
    assert dummy_capture.image_width == 1280


def test_concurrent_pipeline_aborts_immediately_on_kill_switch(tmp_path: Path) -> None:
    stop = threading.Event()
    stop.set()
    executed: list[ProposedAction] = []

    pipeline = ConcurrentPipeline(
        observer=UIAFirstObserver(tree_reader_fn=_sample_tree),
        stop_event=stop,
        execute_fn=lambda action, **_kw: executed.append(action),
        log_path=tmp_path / "kill.jsonl",
    )
    res = asyncio.run(
        pipeline.run_command(
            "Open Notepad and type hello",
            token=ApprovedExecutionToken(approved=True),
        )
    )
    assert res.status == "aborted_by_kill_switch"
    assert executed == []
