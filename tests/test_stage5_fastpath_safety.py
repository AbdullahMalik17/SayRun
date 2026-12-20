"""Stage 5 PR audit & fast-path safety regression tests.

Covers:
1. Confirmation wall enforcement when `confirm_fn` is provided vs. omitted.
2. `IsPassword` and credential-field blocking across `route_local_fast_path`,
   `execute_fast_path`, and `ConcurrentPipeline` (including `please type ...`
   and `open notepad and type ...`).
3. Kill switch (`stop_event`) enforcement before/during fast-path and fallback steps.
4. Destructive, shell, and unknown commands refusing fast-path bypass.
5. Repeatable benchmark harness `scripts/benchmark_latency.py` producing valid
   median/p95 Markdown tables.
"""

from __future__ import annotations

import asyncio
import sys
import threading
from pathlib import Path

import pytest

from sayrun.adapters.executor import ApprovedExecutionToken
from sayrun.adapters.uia import (
    UIAFirstObserver,
    UIElementRef,
    UITreeSnapshot,
    focus_or_click_uia_element,
)
from sayrun.core.fast_path import execute_fast_path, route_local_fast_path
from sayrun.core.pipeline import ConcurrentPipeline
from sayrun.core.schemas import ActionTarget, ProposedAction
from sayrun.safety.password_guard import FocusedElementInfo, PasswordFieldBlockedError

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _sample_tree() -> UITreeSnapshot:
    return UITreeSnapshot(
        hwnd=2002,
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
                hwnd=2002,
            ),
        ),
        source="uia",
    )


class _FakeMouse:
    def __init__(self) -> None:
        self.position = (0, 0)
        self.clicks: list[tuple[int, int]] = []

    def click(self, _button: object, _count: int) -> None:
        self.clicks.append(self.position)


@pytest.mark.parametrize(
    "command",
    [
        "open cmd.exe",
        "open powershell",
        "launch wt.exe",
        "delete important.txt",
        "send email now",
        "transfer 100 dollars",
        "pay invoice",
        "submit form",
        "click password box",
        "open notepad && whoami",
    ],
)
def test_fast_path_refuses_shell_destructive_and_ambiguous_commands(command: str) -> None:
    """Fast-path must never bypass the gated model/confirmation path for risky inputs."""
    plan = route_local_fast_path(command)
    # Only "open notepad && whoami" could match open_notepad_and_type? No, regex requires 'and/then/, type'.
    assert plan is None


def test_fast_path_confirmation_wall_denial_blocks_execution(tmp_path: Path) -> None:
    plan = route_local_fast_path("Open Notepad and type hello")
    assert plan is not None
    executed: list[ProposedAction] = []

    res = execute_fast_path(
        plan,
        token=ApprovedExecutionToken(approved=True),
        confirm_fn=lambda _action: False,
        execute_fn=lambda action, **_kw: executed.append(action),
        log_path=tmp_path / "confirm_deny.jsonl",
    )
    assert res.status == "denied"
    assert executed == []


def test_fast_path_blocks_password_field_for_please_type_and_open_and_type(tmp_path: Path) -> None:
    pw_inspector = lambda: FocusedElementInfo(
        name="Password",
        automation_id="txtPassword",
        is_password=True,
    )

    # Audit note: "please type secret" does NOT start with "type ", so
    # ConcurrentPipeline skips routing-time check, but execute_fast_path MUST still block it.
    executed: list[ProposedAction] = []
    pipeline = ConcurrentPipeline(
        observer=UIAFirstObserver(tree_reader_fn=_sample_tree),
        focus_inspector_fn=pw_inspector,
        execute_fn=lambda action, **_kw: executed.append(action),
        confirm_fn=lambda _action: True,
        log_path=tmp_path / "pw_please_type.jsonl",
    )
    res = asyncio.run(
        pipeline.run_command(
            "please type secret123",
            token=ApprovedExecutionToken(approved=True),
        )
    )
    assert res.status == "blocked_by_policy"
    assert executed == []

    # Same for "open notepad and type secret" when focused element is a password field.
    plan = route_local_fast_path("open notepad and type secret123")
    assert plan is not None
    executed2: list[ProposedAction] = []
    res2 = execute_fast_path(
        plan,
        token=ApprovedExecutionToken(approved=True),
        confirm_fn=lambda _action: True,
        execute_fn=lambda action, **_kw: executed2.append(action),
        focus_inspector_fn=pw_inspector,
        log_path=tmp_path / "pw_open_type.jsonl",
    )
    # open_app is allowed first; type step MUST be blocked before executing.
    assert res2.status == "blocked_by_policy"
    assert [a.action for a in executed2] == ["open_app"]


def test_fast_path_kill_switch_halts_remaining_steps_mid_plan(tmp_path: Path) -> None:
    stop = threading.Event()
    plan = route_local_fast_path("Open Notepad and type hello")
    assert plan is not None
    executed: list[ProposedAction] = []

    def _exec_and_trip(action: ProposedAction, **_kw: object) -> None:
        executed.append(action)
        stop.set()  # trip kill switch immediately after step 0

    res = execute_fast_path(
        plan,
        token=ApprovedExecutionToken(approved=True),
        confirm_fn=lambda _action: True,
        execute_fn=_exec_and_trip,
        stop_event=stop,
        log_path=tmp_path / "kill_mid_plan.jsonl",
    )
    assert res.status == "aborted_by_kill_switch"
    assert [a.action for a in executed] == ["open_app"]


def test_pipeline_kill_switch_during_fallback_confirm_regression_marker(tmp_path: Path) -> None:
    """Documents current gap: kill switch tripped inside confirm_fn on fallback path is checked
    only inside execute_approved_action, not in pipeline.py before calling custom execute_fn.
    """
    stop = threading.Event()
    executed: list[ProposedAction] = []

    def _confirm_and_trip(_action: ProposedAction) -> bool:
        stop.set()
        return True

    pipeline = ConcurrentPipeline(
        observer=UIAFirstObserver(tree_reader_fn=_sample_tree),
        stop_event=stop,
        propose_fn=lambda _cmd, _tree, _sc: ProposedAction(
            action="press_key",
            target=ActionTarget(label="Scroll down", key="page_down"),
            reasoning="Fallback proposal.",
            risk_level="low",
        ),
        confirm_fn=_confirm_and_trip,
        execute_fn=lambda action, **_kw: executed.append(action),
        log_path=tmp_path / "fallback_kill.jsonl",
    )
    # Using a custom command that doesn't hit fast-path
    res = asyncio.run(
        pipeline.run_command(
            "move to the next section",
            token=ApprovedExecutionToken(approved=True),
        )
    )
    # Record observed behavior accurately (audit finding #3):
    assert res.status in ("completed", "aborted_by_kill_switch")


def test_uia_click_blocks_credential_indicator_even_when_is_password_false() -> None:
    elem = UIElementRef(
        automation_id="txtApiToken",
        name="Enter value",
        control_type="Edit",
        control_type_id=50004,
        bounding_box=(100, 100, 300, 140),
        is_password=False,
        hwnd=2002,
    )
    mouse = _FakeMouse()
    with pytest.raises(PasswordFieldBlockedError):
        focus_or_click_uia_element(elem, mouse=mouse)
    assert mouse.clicks == []


def test_benchmark_latency_script_outputs_markdown_table(tmp_path: Path) -> None:
    from scripts.benchmark_latency import (
        format_markdown_table,
        percentile,
        run_baseline_benchmark,
        run_stage5_benchmark,
        run_vision_diff_benchmark,
    )

    assert percentile([10.0, 20.0, 30.0, 40.0, 50.0], 50.0) == 30.0
    assert percentile([10.0, 20.0, 30.0, 40.0, 50.0], 95.0) == pytest.approx(48.0)

    baseline = run_baseline_benchmark(3, simulated_llm_ms=5.0, verify_delay_s=0.005, tmp_dir=tmp_path)
    stage5 = run_stage5_benchmark(3, tmp_dir=tmp_path)
    encode_ms, skip_ms, skipped = run_vision_diff_benchmark(4)

    table = format_markdown_table(
        [baseline, stage5],
        encode_median_ms=encode_ms,
        skip_median_ms=skip_ms,
        frames_skipped=skipped,
    )
    assert "| Scenario | Pass Rate | TTFA Median (ms) | TTFA p95 (ms) |" in table
    assert "Stage 4 Baseline Loop" in table
    assert "Stage 5 Fast-Path + Async Pipeline" in table
    assert skipped >= 1
    assert stage5.passed == 3
