"""Repeatable Stage 5 latency benchmark harness for SayRun.

Measures median and p95 TTFA (command-to-first-action) and TPA (time-per-action)
across N runs (default 10) comparing:
1. Stage 4-style synchronous loop baseline (`run_command_loop` with simulated
   Gemini round-trip and fixed verify delay)
2. Stage 5 `ConcurrentPipeline` with local fast-path routing and UIA-first observer
3. Stage 5 `ChangeDrivenVision` frame-diff skipping (redundant vs. changed frames)

Usage:
    PYTHONPATH=src python scripts/benchmark_latency.py --runs 10
"""

from __future__ import annotations

import argparse
import asyncio
import math
import statistics
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageDraw

from sayrun.adapters.executor import ApprovedExecutionToken
from sayrun.adapters.screenshot import ChangeDrivenVision
from sayrun.adapters.uia import UIAFirstObserver, UIElementRef, UITreeSnapshot
from sayrun.core.pipeline import ConcurrentPipeline
from sayrun.core.runner import run_command_loop
from sayrun.core.schemas import ActionTarget, ScreenCapture, StepProposal
from sayrun.safety.password_guard import FocusedElementInfo


@dataclass(frozen=True, slots=True)
class LatencySummary:
    """Aggregate median/p95 statistics for a benchmark scenario."""

    name: str
    runs: int
    passed: int
    ttfa_median_ms: float
    ttfa_p95_ms: float
    tpa_median_ms: float
    tpa_p95_ms: float
    total_median_ms: float


def percentile(values: list[float], pct: float) -> float:
    """Compute linear-interpolated percentile (0-100) for a non-empty list of floats."""
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (pct / 100.0) * (len(ordered) - 1)
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return ordered[low]
    weight = rank - low
    return ordered[low] * (1.0 - weight) + ordered[high] * weight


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
        ),
        source="uia",
    )


def run_baseline_benchmark(
    runs: int,
    *,
    simulated_llm_ms: float = 60.0,
    verify_delay_s: float = 0.05,
    tmp_dir: Path,
) -> LatencySummary:
    """Measure Stage 4-style synchronous closed loop across `runs` repetitions."""
    ttfas: list[float] = []
    tpas: list[float] = []
    totals: list[float] = []
    passed = 0

    for run_idx in range(runs):
        proposals = iter(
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
        frame_counter = [0]

        def _capture(
            _run_idx: int = run_idx,
            _frame_counter: list[int] = frame_counter,
        ) -> ScreenCapture:
            _frame_counter[0] += 1
            return ScreenCapture(
                jpeg_bytes=f"baseline-frame-{_run_idx}-{_frame_counter[0]}".encode(),
                image_width=1280,
                image_height=720,
                origin_left=0,
                origin_top=0,
                physical_width=1920,
                physical_height=1080,
            )

        def _propose(
            _cmd: str,
            _sc: ScreenCapture,
            _idx: int,
            _hist: object,
            _proposals: object = proposals,
        ) -> StepProposal:
            if simulated_llm_ms > 0:
                time.sleep(simulated_llm_ms / 1000.0)
            return next(_proposals)  # type: ignore[arg-type]

        res = run_command_loop(
            "Open Notepad and type hello",
            capture_fn=_capture,
            propose_fn=_propose,
            confirm_fn=lambda *_a, **_kw: True,
            execute_fn=lambda *_a, **_kw: None,
            verify_fn=lambda a, b: a.jpeg_bytes != b.jpeg_bytes,
            verify_delay_s=verify_delay_s,
            log_path=tmp_dir / f"baseline_{run_idx}.jsonl",
            run_id=f"baseline-{run_idx}",
        )
        if res.final_status == "completed" and res.ttfa_ms is not None:
            passed += 1
            ttfas.append(res.ttfa_ms)
            action_steps = max(1, sum(1 for s in res.steps if s.execution_status == "executed"))
            tpas.append(res.total_latency_ms / action_steps)
            totals.append(res.total_latency_ms)

    return LatencySummary(
        name="Stage 4 Baseline Loop (simulated 60ms LLM + 50ms sleep)",
        runs=runs,
        passed=passed,
        ttfa_median_ms=statistics.median(ttfas) if ttfas else 0.0,
        ttfa_p95_ms=percentile(ttfas, 95.0),
        tpa_median_ms=statistics.median(tpas) if tpas else 0.0,
        tpa_p95_ms=percentile(tpas, 95.0),
        total_median_ms=statistics.median(totals) if totals else 0.0,
    )


def run_stage5_benchmark(runs: int, *, tmp_dir: Path) -> LatencySummary:
    """Measure Stage 5 `ConcurrentPipeline` local fast-path across `runs` repetitions."""
    ttfas: list[float] = []
    tpas: list[float] = []
    totals: list[float] = []
    passed = 0
    token = ApprovedExecutionToken(approved=True)

    async def _run_all() -> None:
        nonlocal passed
        for run_idx in range(runs):
            executed: list[str] = []
            audio_q: asyncio.Queue[bytes] = asyncio.Queue()
            audio_q.put_nowait(b"\x00\x00" * 160)
            audio_q.put_nowait(b"\x00\x00" * 160)

            pipeline = ConcurrentPipeline(
                observer=UIAFirstObserver(tree_reader_fn=_sample_tree),
                focus_inspector_fn=lambda: FocusedElementInfo(name="Text editor", is_password=False),
                execute_fn=lambda action, _executed=executed, **_kw: _executed.append(action.action),
                confirm_fn=lambda _action: True,
                log_path=tmp_dir / f"stage5_{run_idx}.jsonl",
            )
            res = await pipeline.run_command(
                "Open Notepad and type hello",
                token=token,
                audio_queue=audio_q,
                run_id=f"stage5-{run_idx}",
            )
            if (
                res.status == "completed"
                and res.fast_path_used
                and executed == ["open_app", "type"]
                and res.ttfa_ms is not None
                and res.tpa_ms is not None
            ):
                passed += 1
                ttfas.append(res.ttfa_ms)
                tpas.append(res.tpa_ms)
                totals.append(res.total_latency_ms)

    asyncio.run(_run_all())

    return LatencySummary(
        name="Stage 5 Fast-Path + Async Pipeline",
        runs=runs,
        passed=passed,
        ttfa_median_ms=statistics.median(ttfas) if ttfas else 0.0,
        ttfa_p95_ms=percentile(ttfas, 95.0),
        tpa_median_ms=statistics.median(tpas) if tpas else 0.0,
        tpa_p95_ms=percentile(tpas, 95.0),
        total_median_ms=statistics.median(totals) if totals else 0.0,
    )


def run_vision_diff_benchmark(runs: int) -> tuple[float, float, int]:
    """Measure average ms for an encoded changed frame vs. a skipped redundant frame."""
    base_img = Image.new("RGB", (1920, 1080), (240, 240, 240))
    changed_img = base_img.copy()
    draw = ImageDraw.Draw(changed_img)
    draw.rectangle((100, 100, 500, 240), fill=(30, 30, 30))
    draw.text((120, 140), "hello", fill=(255, 255, 255))

    encode_ms: list[float] = []
    skip_ms: list[float] = []
    current = [base_img]
    vision = ChangeDrivenVision(grab_fn=lambda: (current[0], 0, 0))

    # Prime first frame
    vision.capture_if_changed(force=True)

    for idx in range(runs):
        current[0] = base_img if idx % 2 == 0 else changed_img
        t0 = time.perf_counter()
        res = vision.capture_if_changed()
        elapsed = (time.perf_counter() - t0) * 1000.0
        if res.skipped_encode:
            skip_ms.append(elapsed)
        else:
            encode_ms.append(elapsed)

    return (
        statistics.median(encode_ms) if encode_ms else 0.0,
        statistics.median(skip_ms) if skip_ms else 0.0,
        vision.frames_skipped,
    )


def format_markdown_table(
    summaries: list[LatencySummary],
    *,
    encode_median_ms: float | None = None,
    skip_median_ms: float | None = None,
    frames_skipped: int = 0,
) -> str:
    """Render benchmark summaries as a clean Markdown table."""
    lines = [
        "| Scenario | Pass Rate | TTFA Median (ms) | TTFA p95 (ms) | TPA Median (ms) | TPA p95 (ms) | Total Median (ms) |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for s in summaries:
        lines.append(
            f"| {s.name} | {s.passed}/{s.runs} | {s.ttfa_median_ms:.2f} | "
            f"{s.ttfa_p95_ms:.2f} | {s.tpa_median_ms:.2f} | {s.tpa_p95_ms:.2f} | "
            f"{s.total_median_ms:.2f} |"
        )
    if encode_median_ms is not None and skip_median_ms is not None:
        lines.extend(
            [
                "",
                "| Vision Gate Metric | Median (ms) | Frames Skipped |",
                "| --- | ---: | ---: |",
                f"| Downscaled JPEG encode (changed frame, 1920x1080 -> <=960px) | {encode_median_ms:.2f} | 0 |",
                f"| Thumbnail diff skip (redundant frame) | {skip_median_ms:.2f} | {frames_skipped} |",
            ]
        )
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="SayRun Stage 5 latency benchmark harness")
    parser.add_argument("--runs", type=int, default=10, help="Number of benchmark runs per scenario")
    parser.add_argument(
        "--simulated-llm-ms",
        type=float,
        default=60.0,
        help="Simulated Gemini round-trip latency (ms) for Stage 4 baseline",
    )
    args = parser.parse_args()

    with tempfile.TemporaryDirectory() as td:
        tmp_dir = Path(td)
        baseline = run_baseline_benchmark(
            args.runs,
            simulated_llm_ms=args.simulated_llm_ms,
            tmp_dir=tmp_dir,
        )
        stage5 = run_stage5_benchmark(args.runs, tmp_dir=tmp_dir)
        encode_ms, skip_ms, skipped = run_vision_diff_benchmark(max(4, args.runs))

    print(
        format_markdown_table(
            [baseline, stage5],
            encode_median_ms=encode_ms,
            skip_median_ms=skip_ms,
            frames_skipped=skipped,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
