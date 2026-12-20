# SayRun

**Closed-loop Observe–Reason–Approve–Act–Verify desktop assistant for Windows 10/11 — powered by Gemini, guarded by non-bypassable local safety boundaries.**

<p align="center">
  <!-- Replace docs/demo.gif once recorded — see docs/demo-recording.md -->
  <img src="docs/demo.gif" alt="SayRun 30-second demo placeholder: typing a command, approving the confirmation wall, and executing safely in Notepad on Windows" width="760">
</p>

> **Demo GIF placeholder:** `docs/demo.gif` is not yet recorded. Follow [docs/demo-recording.md](docs/demo-recording.md) to capture a clean 30-second clip (`1280×720`, `15 fps`, under 5 MB) showing:
> 1. Running `sayrun "Open Notepad and type hello"`
> 2. Reviewing and approving the local confirmation wall
> 3. Notepad focusing and receiving `hello`
> 4. Triggering the `Ctrl+Alt+X` kill switch or viewing a redacted `logs/actions.jsonl` tail
>
> Close personal apps, enable Windows Do Not Disturb, clear terminal history, and inspect every frame before committing so no API keys or private windows appear.

---

## Easy Download & Install

Requires **Windows 10/11** and a Gemini API key from [Google AI Studio](https://aistudio.google.com/apikey).

### 1. Windows 1-Click Installer (Recommended — No Python Needed)

Download the latest release from [GitHub Releases](https://github.com/AbdullahMalik17/SayRun/releases):

- **Installer:** `SayRun-Setup.exe`
- **Portable archive:** `SayRun-Windows-x64.zip`

> **Release status note:** Prebuilt Windows release binaries are distributed via GitHub Releases as tagged releases are published.

#### Verify integrity (`SHA256SUMS.txt`)

Download `SHA256SUMS.txt` alongside the release file and compare hashes in PowerShell:

```powershell
Get-FileHash .\SayRun-Setup.exe -Algorithm SHA256
# or for the portable zip:
Get-FileHash .\SayRun-Windows-x64.zip -Algorithm SHA256
Get-Content .\SHA256SUMS.txt
```

Only run the file if the printed hash matches `SHA256SUMS.txt` exactly.

#### Windows SmartScreen notice

Unsigned open-source Windows builds may trigger a **Windows Defender SmartScreen** prompt ("Windows protected your PC") on first launch. If you verified the download hash against `SHA256SUMS.txt` from the official GitHub Releases page, click **More info → Run anyway** to proceed.

### 2. Python / CLI Users (1 Command)

Requires **Python 3.11+**:

```powershell
uv tool install sayrun
# or with pip:
pip install sayrun
```

Add your API key to a local `.env` file in your working directory (never commit `.env`), then run a command:

```powershell
"GEMINI_API_KEY=your_key_here" | Out-File -FilePath .env -Encoding utf8
sayrun "Open Notepad and type hello"
```

> **Note on `sayrun init`:** The current `v0.2.0` CLI does **not** include an `init` subcommand. Create `.env` manually as shown above and invoke `sayrun` directly with a command (or omit the command to be prompted once).

### 3. Contributors (From Source)

```powershell
git clone https://github.com/AbdullahMalik17/SayRun.git
cd SayRun

# Install with uv:
uv sync --extra dev
# or with standard pip:
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
```

Optional extra: add `.[voice]` (or `--extra voice`) for `sounddevice` microphone capture.

---

## Verified Stage 5 Latency Benchmark

Measured with the repeatable Stage 5 harness (`scripts/benchmark_latency.py --runs 10`, Windows 10/11, Python 3.14):

```powershell
$env:PYTHONPATH = "src"
python scripts/benchmark_latency.py --runs 10
```

| Scenario | Pass Rate | TTFA Median (ms) | TTFA p95 (ms) | TPA Median (ms) | TPA p95 (ms) | Total Median (ms) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Stage 4 Baseline Loop (simulated 60ms LLM + 50ms sleep) | 10/10 | 61.05 | 64.99 | 144.88 | 147.03 | 289.77 |
| Stage 5 Fast-Path + Async Pipeline | 10/10 | 0.04 | 0.05 | 0.05 | 0.06 | 15.85 |

| Vision Gate Metric | Median (ms) | Frames Skipped |
| --- | ---: | ---: |
| Downscaled JPEG encode (changed frame, 1920×1080 → ≤960px) | 24.43 | 0 |
| Thumbnail diff skip (redundant frame) | 5.72 | 1 |

*Methodology note:* The Stage 4 baseline simulates a 60 ms Gemini round-trip plus a 50 ms fixed post-action verification sleep inside `run_command_loop`. Stage 5 routes allowlisted local commands through `ConcurrentPipeline` with the UIA-first observer and skips redundant JPEG encodes via `ChangeDrivenVision`. Real end-to-end network latency for cloud Gemini calls will vary with API tier and connection quality.

---

## Safety Architecture

Safety decisions are enforced **locally in Python** — model output, UI Automation metadata, screenshots, and OCR are treated as untrusted data and can never authorize an action.

1. **Global Kill Switch (`Ctrl+Alt+X`)** — A dedicated `pynput` daemon listener thread (`src/sayrun/safety/kill_switch.py`) immediately sets shared `threading.Event` and `asyncio.Event` signals to abort in-flight and queued actions, independent of the model or target app.
2. **Deterministic Policy & Confirmation Wall** — Every proposal passes through `src/sayrun/safety/policy.py` and `src/sayrun/safety/confirmation.py` before execution. High-risk categories (send, delete, pay, submit, shell executables, destructive shortcuts) are classified locally regardless of the model's reported `risk_level`, and require explicit user confirmation. Unknown actions fail closed.
3. **`IsPassword` & Credential-Field Protection** — Before any `type` action, `src/sayrun/safety/password_guard.py` queries Windows UI Automation COM (`IUIAutomation::GetFocusedElement` / `CurrentIsPassword`) and credential indicators (password, PIN, OTP). Matches are hard-blocked (`PasswordFieldBlockedError`) before keystrokes or screenshots are sent.
4. **Prompt-Injection Defense** — `src/sayrun/safety/prompt_guard.py` marks screen/UI content as untrusted data; it cannot change local policy, reveal secrets, or satisfy a confirmation prompt.
5. **Privacy-Filtered Action Logging** — Structured JSONL events in `logs/actions.jsonl` (`src/sayrun/observability/action_logger.py`) record timestamps, action category, outcome, and latency while redacting sensitive values, passwords, raw audio, and screenshots.

See [DESIGN.md](DESIGN.md) for the full architecture and test plan, [SECURITY.md](SECURITY.md) for vulnerability reporting, and [AGENTS.md](AGENTS.md) for contributor rules.

---

## Bilingual English / Urdu Status

| Capability | English | Urdu / Roman Urdu | Verification Status |
| --- | --- | --- | --- |
| Typed CLI closed loop | Supported | Not evaluated | Stage 1–5 unit/smoke tests & 10/10 Stage 5 harness |
| Live API stop words (`stop`, `cancel`, `ruko`, `rok do`, `band karo`, `رکو`, `روک دو`) | Unit-tested | Unit-tested | Stage 4 unit test (`test_is_stop_command_english_and_urdu`) |
| Live end-to-end voice streaming & desktop execution | Not live-eval'd in CI | **Not verified** | No live Stage 4 Urdu eval results recorded in repo |

*Only claims backed by tests in this repository are listed above. Full Urdu voice support is not claimed until live bilingual voice evaluations pass.*

---

## CLI Reference

Verified against `python -m sayrun --help` (`src/sayrun/cli.py`, version `0.2.0`):

```text
sayrun [-h] [--model MODEL] [--max-steps MAX_STEPS]
       [--max-unchanged-repeats MAX_UNCHANGED_REPEATS]
       [--step-timeout STEP_TIMEOUT] [--max-retries MAX_RETRIES]
       [--single-step] [--log-path LOG_PATH] [command ...]
```

| Argument / Flag | Default | Description |
| --- | --- | --- |
| `command` | prompt once if omitted | Typed desktop command (e.g., `"Open Notepad and type hello"`). |
| `-h`, `--help` | — | Show CLI help message and exit. |
| `--model MODEL` | `SAYRUN_GEMINI_MODEL` or `gemini-2.5-flash` | Optional Gemini model override. |
| `--max-steps MAX_STEPS` | `10` | Hard cap on closed-loop steps per run. |
| `--max-unchanged-repeats MAX_UNCHANGED_REPEATS` | `3` | Halt if the same action repeats this many times without screen change. |
| `--step-timeout STEP_TIMEOUT` | `15.0` | Per-step Gemini API timeout in seconds. |
| `--max-retries MAX_RETRIES` | `4` | Transient per-step API retries with exponential backoff. |
| `--single-step` | `false` | Execute at most a single Stage 1 action rather than the closed execution loop. |
| `--log-path LOG_PATH` | `logs/actions.jsonl` | Destination JSONL path for action and latency records. |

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

See [CONTRIBUTING.md](CONTRIBUTING.md) and [docs/GOOD_FIRST_ISSUES.md](docs/GOOD_FIRST_ISSUES.md) to get started with a first pull request.

---

## Post-v1 Roadmap

- **`winget` Package Manifest** — Publish a community manifest so Windows users can install SayRun via `winget install`.
- **Cross-Platform UI Accessibility Backends**
  - **macOS:** Accessibility API (`AXUIElement` / PyObjC) adapter mirroring the Windows UIA-first observer and `IsPassword` (`AXSecureTextField`) guard.
  - **Linux:** AT-SPI2 (`pyatspi` / D-Bus) observer adapter for semantic control discovery and credential-field blocking across GNOME/KDE/Wayland environments.
- **Optional MCP Server Mode** — Expose SayRun's policy-gated observation and action tools as an optional Model Context Protocol (MCP) server while keeping the local confirmation wall, `Ctrl+Alt+X` kill switch, and `IsPassword` blocker strictly non-bypassable.
- **Live Bilingual Voice Evals** — Add recorded synthetic/consented English, Urdu, and Roman Urdu evaluation suites covering `gemini-live-1` barge-in, transcription accuracy, and tool-proposal fidelity.
