# Contributing to SayRun

Thank you for your interest in contributing to **SayRun**. SayRun is a Windows desktop assistant with strict local safety boundaries, so contributions should stay focused, tested, and faithful to the architecture in [DESIGN.md](DESIGN.md).

## Before You Start

- Read [DESIGN.md](DESIGN.md) to understand the Observe–Reason–Approve–Act–Verify loop and non-bypassable safety gates.
- **Using an AI coding agent?** Read [AGENTS.md](AGENTS.md) first. It defines shared repository rules for Antigravity, GitHub Copilot, and any other coding agents (branch flow, file ownership, safety boundaries, and privacy rules).
- Looking for a starter task? Check [docs/GOOD_FIRST_ISSUES.md](docs/GOOD_FIRST_ISSUES.md).

## Local Development Setup

Requirements: **Windows 10/11**, **Python 3.11+**.

```powershell
# Clone and enter the repository
git clone https://github.com/AbdullahMalik17/SayRun.git
cd SayRun

# Create a virtual environment and install with dev (and optional voice) extras
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev,voice]"
```

If you plan to run live Gemini calls locally, keep your API key in a local `.env` file (already gitignored):

```powershell
"GEMINI_API_KEY=your_key_here" | Out-File -FilePath .env -Encoding utf8
```

Never commit `.env`, API keys, personal audio, screenshots, or raw desktop logs.

## Running Linting and Tests

CI (`.github/workflows/ci.yml`) runs `ruff check`, `pytest`, and a `gitleaks` secret scan on every push and pull request.

```powershell
# Lint
ruff check

# Run the full test suite
$env:PYTHONPATH = "src"
pytest

# Run a single test file while iterating
pytest tests/test_stage3_safety_smoke.py
```

When changing performance-sensitive paths, run the latency benchmark harness (requires Stage 5 files to be present):

```powershell
$env:PYTHONPATH = "src"
python scripts/benchmark_latency.py --runs 10
```

## Branch & Pull Request Flow

- **One branch per feature or stage** — never commit or develop directly on `main`.
  - Stage work uses `stage-N-short-topic` (for example, `stage-6-release`).
  - Community contributions should use a focused topic branch such as `feat/add-calc-allowlist`, `fix/uia-focus-fallback`, or `docs/urdu-eval-fixtures`.
- Keep each pull request small and scoped to one change.
- Include synthetic test data only — never include real passwords, personal screenshots, or audio recordings in fixtures.
- Do not weaken or bypass any local safety boundary:
  - Global kill switch (`Ctrl+Alt+X` in `src/sayrun/safety/kill_switch.py`)
  - Deterministic policy classifier & confirmation wall (`src/sayrun/safety/policy.py`, `src/sayrun/safety/confirmation.py`)
  - `IsPassword` and credential-field hard block (`src/sayrun/safety/password_guard.py`)
  - Untrusted-data / prompt-injection guards (`src/sayrun/safety/prompt_guard.py`)
  - Privacy-filtered logging (`src/sayrun/observability/action_logger.py`)
- Ensure `ruff check` and `pytest` pass locally before opening a PR.

## Repository Layout

| Path | Responsibility |
| --- | --- |
| `src/sayrun/core/` | Orchestration, event/action schemas, local fast-path coordination |
| `src/sayrun/adapters/` | OS accessibility, screenshot capture, executor, and Gemini adapters |
| `src/sayrun/safety/` | Policy checks, confirmations, credential-field blocking, kill switch, prompt guards |
| `src/sayrun/voice/` | Gemini Live API streaming client and policy-gated tool dispatcher |
| `src/sayrun/observability/` | Privacy-filtered JSONL action and latency logging |
| `tests/` | Unit and smoke tests aligned by stage |
| `docs/` | Guides, demo recording checklist, and starter issue backlog |
