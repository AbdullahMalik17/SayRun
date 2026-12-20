# SayRun

**Closed-loop Observe–Reason–Approve–Act–Verify desktop assistant for Windows 10/11 — powered by Gemini, guarded by non-bypassable local safety boundaries.**

<p align="center">
  <!-- Replace docs/demo.gif once recorded — see docs/demo-recording.md -->
  <img src="docs/demo.gif" alt="SayRun 30-second demo placeholder: typing a command, approving the confirmation wall, and executing safely in Notepad on Windows" width="760">
</p>

> **Demo GIF placeholder:** `docs/demo.gif` is not yet recorded. Follow [docs/demo-recording.md](docs/demo-recording.md) to capture a clean 30-second clip showing the command, confirmation wall, Notepad execution, and `Ctrl+Alt+X` kill switch (with no secrets or personal windows visible).

---

## 3-Command Windows Quickstart

Requires **Windows 10/11**, **Python 3.11+**, and a Gemini API key from [Google AI Studio](https://aistudio.google.com/apikey).

```powershell
# 1. Clone the repository
git clone https://github.com/AbdullahMalik17/SayRun.git; cd SayRun

# 2. Install into a virtual environment (pick uv or pip)
uv venv; uv pip install -e ".[voice]"
#   or with standard pip:
# python -m venv .venv; .\.venv\Scripts\Activate.ps1; pip install -e ".[voice]"

# 3. Configure your local .env and run SayRun
"GEMINI_API_KEY=your_key_here" | Out-File -FilePath .env -Encoding utf8; sayrun "Open Notepad and type hello"
```

> Never commit `.env` (it is already in `.gitignore`). Optional extras: `.[voice]` adds `sounddevice` for microphone capture; `.[dev]` adds `pytest` and `ruff`.

---

## Verified Stage 5 Latency Benchmark

Measured with the repeatable Stage 5 harness (`scripts/benchmark_latency.py --runs 10`, Windows 10/11, Python 3.14.6):

```powershell
$env:PYTHONPATH = "src"
python scripts/benchmark_latency.py --runs 10
```

| Scenario | Pass Rate | TTFA Median (ms) | TTFA p95 (ms) | TPA Median (ms) | TPA p95 (ms) | Total Median (ms) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Stage 4 Baseline Loop (simulated 60 ms LLM + 50 ms sleep) | 10/10 | 61.04 | 74.69 | 151.99 | 409.07 | 303.99 |
| Stage 5 Fast-Path + Async Pipeline | 10/10 | 0.03 | 0.07 | 0.05 | 0.07 | 13.75 |

| Vision Gate Metric | Median (ms) | Frames Skipped |
| --- | ---: | ---: |
| Downscaled JPEG encode (changed frame, 1920×1080 → ≤960 px) | 20.12 | 0 |
| Thumbnail diff skip (redundant frame) | 4.71 | 1 |

*Methodology note:* The Stage 4 baseline simulates a 60 ms Gemini round-trip plus a 50 ms fixed post-action verification sleep inside `run_command_loop`. Stage 5 routes allowlisted local commands through `ConcurrentPipeline` with the UIA-first observer and skips redundant JPEG encodes via `ChangeDrivenVision`. Real end-to-end network latency for cloud Gemini calls will vary with API tier and connection quality.

---

## Safety Architecture

Safety decisions are enforced **locally in Python** — model output, UI Automation metadata, screenshots, and OCR are treated as untrusted data and can never authorize an action.

1. **Global Kill Switch (`Ctrl+Alt+X`)** — A dedicated `pynput` daemon listener thread (`src/sayrun/safety/kill_switch.py`) immediately sets shared `threading.Event` and `asyncio.Event` signals to abort in-flight and queued actions, independent of the model or target app.
2. **Deterministic Policy & Confirmation Wall** — Every proposal passes through `src/sayrun/safety/policy.py` and `src/sayrun/safety/confirmation.py` before execution. High-risk categories (send, delete, pay, submit, shell executables, destructive shortcuts) are classified locally regardless of the model's reported `risk_level`, and require explicit user confirmation. Unknown actions fail closed.
3. **`IsPassword` & Credential-Field Protection** — Before any `type` action, `src/sayrun/safety/password_guard.py` queries Windows UI Automation COM (`IUIAutomation::GetFocusedElement` / `CurrentIsPassword`) and credential indicators (password, PIN, OTP). Matches are hard-blocked (`PasswordFieldBlockedError`) before keystrokes or screenshots are sent.
4. **Prompt-Injection Defense** — `src/sayrun/safety/prompt_guard.py` marks screen/UI content as untrusted data; it cannot change local policy, reveal secrets, or satisfy a confirmation prompt.
5. **Privacy-Filtered Action Logging** — Structured JSONL events in `logs/actions.jsonl` (`src/sayrun/observability/action_logger.py`) record timestamps, action category, outcome, and latency while redacting sensitive values, passwords, raw audio, and screenshots.

See [DESIGN.md](DESIGN.md) for the full architecture and Stage 1–6 test plan, and [AGENTS.md](AGENTS.md) for contributor rules.

---

## Bilingual English / Urdu Status

| Capability | English | Urdu / Roman Urdu | Verification Status |
| --- | --- | --- | --- |
| Typed CLI closed loop | Supported | Not evaluated | Stage 1–5 unit/smoke tests & 10/10 Stage 5 harness |
| Live API stop words (`stop`, `cancel`, `ruko`, `rok do`, `رکو`, etc.) | Unit-tested | Unit-tested | Stage 4 unit test (`test_is_stop_command_english_and_urdu`) |
| Live end-to-end voice streaming & desktop execution | Not live-eval'd in CI | **Not verified** | No live Stage 4 Urdu eval results recorded in repo |

*Only claims backed by tests in this repository are listed above. Live bilingual English/Urdu voice evaluations are planned before claiming full Urdu voice support.*

---

## Development & Verification

```powershell
# Run lint and test suite
ruff check
pytest

# Run Stage 5 latency benchmark
$env:PYTHONPATH = "src"
python scripts/benchmark_latency.py --runs 10
```

CLI flags: `sayrun --help` (supports `--model`, `--max-steps`, `--max-unchanged-repeats`, `--step-timeout`, `--max-retries`, `--single-step`, `--log-path`).

---

## Roadmap

- **Cross-Platform UI Accessibility Backends**
  - **macOS:** Accessibility API (`AXUIElement` / PyObjC) adapter mirroring the Windows UIA-first observer and `IsPassword` (`AXSecureTextField`) guard.
  - **Linux:** AT-SPI2 (`pyatspi` / D-Bus) observer adapter for semantic control discovery and credential-field blocking across GNOME/KDE/Wayland environments.
- **Optional MCP Server Integration**
  - Expose SayRun's policy-gated observation and action tools as an optional Model Context Protocol (MCP) server while keeping the local confirmation wall, `Ctrl+Alt+X` kill switch, and `IsPassword` blocker strictly non-bypassable.
- **Live Bilingual Voice Evals**
  - Add recorded synthetic/consented English, Urdu, and Roman Urdu evaluation suites covering `gemini-live-1` barge-in, transcription accuracy, and tool-proposal fidelity.
