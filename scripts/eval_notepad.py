"""Repeatable Stage 2 local benchmark runner for 'Open Notepad and type hello' (10/10 gate)."""

from __future__ import annotations

import argparse
import io
import math
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO

# Ensure `src/` is importable when running `python scripts/eval_notepad.py` directly.
_REPO_ROOT = Path(__file__).resolve().parents[1]
_SRC_DIR = _REPO_ROOT / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from sayrun.adapters.executor import execute_approved_action
from sayrun.adapters.gemini import DEFAULT_STEP_TIMEOUT_S, propose_next_action
from sayrun.adapters.screenshot import (
    capture_downscaled_screenshot,
    enable_windows_dpi_awareness,
    verify_screen_changed,
)
from sayrun.adapters.win32_utils import (
    list_visible_windows_by_class,
    post_close_window,
    read_child_edit_texts,
)
from sayrun.core.runner import DEFAULT_MAX_STEPS, LoopRunResult, run_command_loop
from sayrun.core.schemas import (
    ProposedAction,
    ScreenCapture,
    StepHistoryEntry,
    StepProposal,
)
from sayrun.observability.action_logger import DEFAULT_LOG_PATH
from sayrun.safety.confirmation import (
    evaluate_policy,
    format_proposal_for_terminal,
    request_user_confirmation,
)

DEFAULT_BENCHMARK_COMMAND = "Open Notepad and type hello"
DEFAULT_EXPECTED_TEXT = "hello"
DEFAULT_RUN_COUNT = 10


@dataclass(frozen=True, slots=True)
class NotepadWindowState:
    """Observed Win32 ground-truth state of a visible Notepad window."""

    hwnd: int
    title: str
    is_foreground: bool
    editor_texts: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class EvalRunOutcome:
    """Ground-truth verification and latency metrics for a single benchmark run."""

    run_number: int
    run_id: str
    passed: bool
    final_status: str
    step_count: int
    executed_actions: tuple[str, ...]
    ttfa_ms: float | None
    total_latency_ms: float
    step_latencies_ms: tuple[float, ...]
    notepad_open: bool
    notepad_foreground: bool
    observed_text: str
    failure_reason: str | None = None


def _find_win11_notepad_state_dirs() -> list[Path]:
    """Locate Windows 11 packaged Notepad `TabState` and `WindowState` session directories."""
    local_app_data = os.environ.get("LOCALAPPDATA")
    if not local_app_data:
        return []
    packages_dir = Path(local_app_data) / "Packages"
    if not packages_dir.is_dir():
        return []
    dirs: list[Path] = []
    for pkg in packages_dir.glob("Microsoft.WindowsNotepad_*"):
        for sub in ("TabState", "WindowState"):
            candidate = pkg / "LocalState" / sub
            if candidate.is_dir():
                dirs.append(candidate)
    return dirs


def _clear_state_files(state_dirs: Sequence[Path]) -> None:
    """Clear transient Win11 Notepad session files so each benchmark run opens a blank tab."""
    for directory in state_dirs:
        for item in directory.iterdir():
            if item.is_file():
                try:
                    item.unlink()
                except OSError:
                    pass


@contextmanager
def isolated_notepad_session_state(*, enabled: bool) -> Iterator[Sequence[Path]]:
    """Back up and restore Win11 Notepad TabState & WindowState around the benchmark."""
    state_dirs = _find_win11_notepad_state_dirs() if enabled else []
    if not state_dirs:
        yield ()
        return

    with tempfile.TemporaryDirectory(prefix="sayrun_notepad_state_") as tmp_root:
        backups: list[tuple[Path, Path]] = []
        for idx, st_dir in enumerate(state_dirs):
            bdir = Path(tmp_root) / f"st_{idx}"
            bdir.mkdir(parents=True, exist_ok=True)
            for entry in st_dir.iterdir():
                if entry.is_file():
                    shutil.copy2(entry, bdir / entry.name)
            backups.append((st_dir, bdir))

        try:
            _clear_state_files(state_dirs)
            yield state_dirs
        finally:
            _clear_state_files(state_dirs)
            for st_dir, bdir in backups:
                for saved in bdir.iterdir():
                    if saved.is_file():
                        try:
                            shutil.copy2(saved, st_dir / saved.name)
                        except OSError:
                            pass


def inspect_visible_notepad_windows(
    *,
    exclude_hwnds: set[int] | None = None,
) -> list[NotepadWindowState]:
    """Inspect all visible top-level Windows Notepad instances (including minimized) and read buffers."""
    if sys.platform != "win32":
        return []

    top_windows = list_visible_windows_by_class(
        ("Notepad",),
        exclude_hwnds=exclude_hwnds,
        min_size=0,
    )
    return [
        NotepadWindowState(
            hwnd=win.hwnd,
            title=win.title,
            is_foreground=win.is_foreground,
            editor_texts=read_child_edit_texts(win.hwnd),
        )
        for win in top_windows
    ]


def cleanup_benchmark_notepad_windows(
    *,
    preserve_hwnds: set[int],
    tabstate_dirs: Sequence[Path] = (),
    timeout_s: float = 2.5,
) -> None:
    """Close spawned benchmark Notepads and wipe transient TabState so next run starts blank."""
    if sys.platform != "win32":
        return

    if not preserve_hwnds:
        subprocess.run(
            ["taskkill", "/F", "/IM", "Notepad.exe"],
            capture_output=True,
            check=False,
        )
        time.sleep(0.15)
        _clear_state_files(tabstate_dirs)
        return

    targets = inspect_visible_notepad_windows(exclude_hwnds=preserve_hwnds)
    for win in targets:
        post_close_window(win.hwnd)

    deadline = time.perf_counter() + timeout_s
    while time.perf_counter() < deadline:
        if not inspect_visible_notepad_windows(exclude_hwnds=preserve_hwnds):
            return
        time.sleep(0.08)


def _percentile(sorted_values: Sequence[float], pct: float) -> float:
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return sorted_values[0]
    rank = (pct / 100.0) * (len(sorted_values) - 1)
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return sorted_values[low]
    weight = rank - low
    return sorted_values[low] * (1.0 - weight) + sorted_values[high] * weight


def format_latency_stats(values: Sequence[float]) -> str:
    """Format min / mean / p50 / p95 / max latency summary in milliseconds."""
    if not values:
        return "n/a"
    ordered = sorted(float(v) for v in values)
    mean_v = statistics.fmean(ordered)
    p50_v = _percentile(ordered, 50.0)
    p95_v = _percentile(ordered, 95.0)
    return (
        f"min={ordered[0]:.1f} ms | mean={mean_v:.1f} ms | "
        f"p50={p50_v:.1f} ms | p95={p95_v:.1f} ms | max={ordered[-1]:.1f} ms"
    )


def _make_benchmark_confirm_fn(*, interactive: bool, stream: TextIO):
    """Build the confirmation gate callback used during benchmark execution."""
    if interactive:
        return request_user_confirmation

    def _auto_approve_gate(
        proposal: ProposedAction,
        *,
        input_fn=input,
        output_stream: TextIO | None = None,
    ) -> bool:
        _ = input_fn
        target_out = output_stream if output_stream is not None else stream
        decision = evaluate_policy(proposal)
        if not decision.allowed:
            return False
        target_out.write(format_proposal_for_terminal(proposal) + "\n")
        target_out.write("[eval-gate] Approved policy-validated benchmark action.\n")
        target_out.flush()
        return True

    return _auto_approve_gate


def evaluate_single_run(
    run_number: int,
    *,
    command: str,
    expected_text: str,
    max_steps: int,
    step_timeout_s: float,
    model: str | None,
    interactive: bool,
    log_path: Path,
    preserve_hwnds: set[int],
    tabstate_dirs: Sequence[Path],
    output_stream: TextIO,
    error_stream: TextIO,
) -> EvalRunOutcome:
    """Execute one independent closed-loop run and verify OS-level Notepad state."""
    cleanup_benchmark_notepad_windows(
        preserve_hwnds=preserve_hwnds,
        tabstate_dirs=tabstate_dirs,
    )

    def _propose(
        cmd: str,
        capture: ScreenCapture,
        step_index: int,
        history: Sequence[StepHistoryEntry],
    ) -> StepProposal:
        return propose_next_action(
            cmd,
            capture,
            step_index=step_index,
            history=history,
            model=model,
            timeout_s=step_timeout_s,
            max_retries=0,
        )

    executed_actions: list[str] = []
    open_after_last_act = False
    fg_after_last_act = False
    text_after_last_act = ""

    def _tracked_execute(proposal: ProposedAction, **kwargs: Any) -> None:
        nonlocal open_after_last_act, fg_after_last_act, text_after_last_act
        execute_approved_action(proposal, **kwargs)
        executed_actions.append(proposal.action)
        time.sleep(0.05)
        wins = inspect_visible_notepad_windows(exclude_hwnds=preserve_hwnds)
        open_after_last_act = len(wins) > 0
        fg_after_last_act = any(w.is_foreground for w in wins)
        act_texts = [txt for w in wins for txt in w.editor_texts]
        matched = next((t for t in act_texts if t == expected_text), None)
        text_after_last_act = (
            matched if matched is not None else (act_texts[0] if act_texts else "")
        )

    confirm_fn = _make_benchmark_confirm_fn(interactive=interactive, stream=output_stream)

    loop_result: LoopRunResult = run_command_loop(
        command,
        max_steps=max_steps,
        step_timeout_s=step_timeout_s,
        capture_fn=capture_downscaled_screenshot,
        propose_fn=_propose,
        confirm_fn=confirm_fn,
        execute_fn=_tracked_execute,
        verify_fn=verify_screen_changed,
        output_stream=output_stream,
        error_stream=error_stream,
        log_path=log_path,
    )

    time.sleep(0.08)
    spawned_windows = inspect_visible_notepad_windows(exclude_hwnds=preserve_hwnds)
    notepad_open = len(spawned_windows) > 0 or open_after_last_act
    notepad_fg = any(w.is_foreground for w in spawned_windows) or fg_after_last_act

    if spawned_windows:
        observed_texts = [txt for w in spawned_windows for txt in w.editor_texts]
        matched_text = next((t for t in observed_texts if t == expected_text), None)
        primary_text = (
            matched_text
            if matched_text is not None
            else (observed_texts[0] if observed_texts else text_after_last_act)
        )
    else:
        primary_text = text_after_last_act

    reasons: list[str] = []
    if loop_result.final_status != "completed" or loop_result.exit_code != 0:
        reasons.append(
            f"loop final_status={loop_result.final_status!r} (error={loop_result.error!r})"
        )
    if "open_app" not in executed_actions or "type" not in executed_actions:
        reasons.append(f"expected both open_app and type actions, got {executed_actions!r}")
    if not notepad_open:
        reasons.append("no spawned Notepad window detected")
    elif not notepad_fg:
        reasons.append("spawned Notepad window never held foreground focus")
    if primary_text != expected_text:
        reasons.append(f"expected editor text {expected_text!r}, got {primary_text!r}")

    passed = len(reasons) == 0
    failure_reason = "; ".join(reasons) if reasons else None

    cleanup_benchmark_notepad_windows(
        preserve_hwnds=preserve_hwnds,
        tabstate_dirs=tabstate_dirs,
    )

    return EvalRunOutcome(
        run_number=run_number,
        run_id=loop_result.run_id,
        passed=passed,
        final_status=loop_result.final_status,
        step_count=len(loop_result.steps),
        executed_actions=tuple(executed_actions),
        ttfa_ms=loop_result.ttfa_ms,
        total_latency_ms=loop_result.total_latency_ms,
        step_latencies_ms=tuple(step.step_latency_ms for step in loop_result.steps),
        notepad_open=notepad_open,
        notepad_foreground=notepad_fg,
        observed_text=primary_text,
        failure_reason=failure_reason,
    )


def build_arg_parser() -> argparse.ArgumentParser:
    """Create CLI argument parser for `scripts/eval_notepad.py`."""
    parser = argparse.ArgumentParser(
        prog="python scripts/eval_notepad.py",
        description="Execute SayRun's 'Open Notepad and type hello' 10/10 Stage 2 benchmark.",
    )
    parser.add_argument(
        "--runs",
        type=int,
        default=DEFAULT_RUN_COUNT,
        help=f"Number of consecutive independent runs (default: {DEFAULT_RUN_COUNT}).",
    )
    parser.add_argument(
        "--command",
        default=DEFAULT_BENCHMARK_COMMAND,
        help=f"Command to execute on each run (default: {DEFAULT_BENCHMARK_COMMAND!r}).",
    )
    parser.add_argument(
        "--expected-text",
        default=DEFAULT_EXPECTED_TEXT,
        help=f"Exact text expected inside Notepad after each run (default: {DEFAULT_EXPECTED_TEXT!r}).",
    )
    parser.add_argument(
        "--max-steps",
        type=int,
        default=DEFAULT_MAX_STEPS,
        help=f"Hard max_steps cap per run (default: {DEFAULT_MAX_STEPS}).",
    )
    parser.add_argument(
        "--step-timeout",
        type=float,
        default=DEFAULT_STEP_TIMEOUT_S,
        help=f"Per-step Gemini API timeout in seconds (default: {DEFAULT_STEP_TIMEOUT_S}).",
    )
    parser.add_argument(
        "--model",
        default=None,
        help="Optional Gemini model override (defaults to SAYRUN_GEMINI_MODEL or gemini-2.5-flash).",
    )
    parser.add_argument(
        "--cooldown-s",
        type=float,
        default=0.4,
        help="Pause in seconds between consecutive runs after window cleanup (default: 0.4).",
    )
    parser.add_argument(
        "--interactive",
        action="store_true",
        help="Prompt interactively for [y/N] confirmation at every step instead of benchmark auto-gate.",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Stream per-step proposal boxes to stdout during runs.",
    )
    parser.add_argument(
        "--log-path",
        type=Path,
        default=DEFAULT_LOG_PATH,
        help="JSONL audit log destination (default: logs/actions.jsonl).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run N consecutive Notepad benchmark trials and print pass-rate & latency report."""
    args = build_arg_parser().parse_args(list(argv) if argv is not None else None)
    if args.runs < 1:
        sys.stderr.write("Error: --runs must be at least 1.\n")
        return 2

    if sys.platform != "win32":
        sys.stderr.write("Error: scripts/eval_notepad.py requires Windows 10/11.\n")
        return 2

    enable_windows_dpi_awareness()

    # Guard user work: if a Notepad window with real user text or a named file is open, refuse
    # rather than typing into user notes; otherwise clean up any leftover scratch Notepad window.
    initial_notepads = inspect_visible_notepad_windows()
    for win in initial_notepads:
        lower_title = win.title.lower()
        is_named_file = (
            lower_title.endswith("- notepad")
            and not lower_title.startswith(("untitled", "*untitled", f"*{args.expected_text.lower()}"))
            and max((len(t.strip()) for t in win.editor_texts), default=0) > 15
        )
        if is_named_file:
            sys.stderr.write(
                f"Error: Active user Notepad window detected ({win.title!r}). "
                "Please save and close open Notepad documents before running eval_notepad.py.\n"
            )
            return 2

    preexisting_hwnds: set[int] = set()
    if initial_notepads:
        subprocess.run(
            ["taskkill", "/F", "/IM", "Notepad.exe"],
            capture_output=True,
            check=False,
        )
        time.sleep(0.2)

    outcomes: list[EvalRunOutcome] = []
    print(f"=== SayRun Stage 2 Benchmark ({args.runs} consecutive runs) ===")
    print(f"Command       : {args.command!r}")
    print(f"Expected Text : {args.expected_text!r}")
    print(f"Max Steps     : {args.max_steps} | Step Timeout: {args.step_timeout:.1f}s")
    print(f"Log Path      : {args.log_path}")
    print("-" * 78)
    sys.stdout.flush()

    with isolated_notepad_session_state(enabled=not preexisting_hwnds) as tabstate_dirs:
        for idx in range(1, args.runs + 1):
            step_out: TextIO = sys.stdout if args.verbose else io.StringIO()
            step_err: TextIO = sys.stderr if args.verbose else io.StringIO()

            outcome = evaluate_single_run(
                idx,
                command=args.command,
                expected_text=args.expected_text,
                max_steps=args.max_steps,
                step_timeout_s=args.step_timeout,
                model=args.model,
                interactive=args.interactive,
                log_path=args.log_path,
                preserve_hwnds=preexisting_hwnds,
                tabstate_dirs=tabstate_dirs,
                output_stream=step_out,
                error_stream=step_err,
            )
            outcomes.append(outcome)

            badge = "PASS" if outcome.passed else "FAIL"
            ttfa_str = f"{outcome.ttfa_ms:.1f} ms" if outcome.ttfa_ms is not None else "n/a"
            actions_str = "->".join(outcome.executed_actions) if outcome.executed_actions else "none"
            line = (
                f"Run {idx:02d}/{args.runs:02d} | {badge} | "
                f"status={outcome.final_status} | steps={outcome.step_count} ({actions_str}) | "
                f"ttfa={ttfa_str} | total={outcome.total_latency_ms:.1f} ms | "
                f"fg={outcome.notepad_foreground} | text={outcome.observed_text!r}"
            )
            if outcome.failure_reason:
                line += f" | reason: {outcome.failure_reason}"
            print(line)
            sys.stdout.flush()

            if idx < args.runs and args.cooldown_s > 0:
                time.sleep(args.cooldown_s)

    passed_runs = [o for o in outcomes if o.passed]
    pass_count = len(passed_runs)
    pass_rate_pct = (pass_count / args.runs) * 100.0

    total_latencies = [o.total_latency_ms for o in outcomes]
    ttfa_latencies = [o.ttfa_ms for o in outcomes if o.ttfa_ms is not None]
    all_step_latencies = [lat for o in outcomes for lat in o.step_latencies_ms]
    step_counts = [float(o.step_count) for o in outcomes]

    print("-" * 78)
    print("=== Benchmark Summary ===")
    print(f"Pass Rate          : {pass_count}/{args.runs} ({pass_rate_pct:.1f}%)")
    print(f"Run Latency        : {format_latency_stats(total_latencies)}")
    print(f"TTFA Latency       : {format_latency_stats(ttfa_latencies)}")
    print(f"Step Latency       : {format_latency_stats(all_step_latencies)}")
    if step_counts:
        print(
            f"Steps per Run      : min={min(step_counts):.0f} | "
            f"mean={statistics.fmean(step_counts):.2f} | max={max(step_counts):.0f}"
        )
    print("=========================")
    sys.stdout.flush()

    return 0 if pass_count == args.runs else 1


if __name__ == "__main__":
    raise SystemExit(main())
