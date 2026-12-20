# Good First Issues

Welcome to **SayRun**! Below are **8 small, concrete starter issues** designed to be completed in a single focused pull request on a topic branch. Before starting, read [CONTRIBUTING.md](../CONTRIBUTING.md) and (if using an AI coding agent) [AGENTS.md](../AGENTS.md).

> **Ground rules for all starter issues:** Use synthetic test data only, keep all local safety boundaries intact, and ensure `ruff check` and `pytest` pass.

---

### 1. Add Calculator (`calc.exe`) to `SAFE_APP_ALLOWLIST` with policy tests
- **Area:** `src/sayrun/safety/policy.py`, `tests/test_stage3_safety_smoke.py`
- **Scope:** Add `"calc": "calc.exe"` and `"calc.exe": "calc.exe"` to `SAFE_APP_ALLOWLIST`, and add unit tests verifying that `open_app("calc.exe")` is allowed while shells (`cmd.exe`, `powershell.exe`) and unknown executables remain blocked.
- **Done when:** Focused policy tests pass and no destructive/shell guard rules are weakened.

### 2. Add a local fast-path command for opening Calculator
- **Area:** `src/sayrun/core/fast_path.py`, `tests/test_stage5_fastpath_safety.py`
- **Scope:** *(Requires Stage 5 files merged.)* Add a deterministic regex rule for `open calculator` / `open calc` that routes through `_validate_plan_against_policy()` before returning a `FastPathPlan`.
- **Done when:** Unit tests verify the fast-path matches `open calc`, rejects ambiguous/destructive follow-ups (falling back to the gated path), and never bypasses `evaluate_policy()`.

### 3. Add a macOS accessibility adapter stub (`AXUIElement` interface)
- **Area:** `src/sayrun/adapters/` (new module, e.g., `macos_ax.py`), `tests/`
- **Scope:** Define a small, platform-guarded interface stub mirroring Windows UIA observer methods (`read_tree`, `get_focused_element`) that raises `NotImplementedError` on non-macOS platforms and includes a clear docstring noting `AXSecureTextField` mapping for password protection.
- **Done when:** Importing the module works safely on Windows CI without macOS dependencies, and unit tests verify fail-closed behavior.

### 4. Add a Linux AT-SPI2 accessibility adapter stub
- **Area:** `src/sayrun/adapters/` (new module, e.g., `linux_atspi.py`), `tests/`
- **Scope:** Mirror the macOS stub for Linux AT-SPI2 (`pyatspi` / D-Bus), exposing clean placeholder methods and documenting how password-role detection will map to `FocusedElementInfo.is_password`.
- **Done when:** Module imports cleanly on Windows CI and unit tests confirm fail-closed `NotImplementedError` behavior.

### 5. Expand synthetic Urdu and Roman Urdu voice eval fixtures
- **Area:** `tests/test_stage4_voice_smoke.py` (or a new `tests/fixtures/` JSON file)
- **Scope:** Add synthetic text-only test fixtures covering English, Urdu script (`رکو`, `نوٹ پیڈ کھولو`), and Roman Urdu (`ruko`, `rok do`, `notepad kholo aur salam likho`) stop/cancel phrases and command transcripts.
- **Done when:** `is_stop_command()` passes all new positive and negative (non-stop) test cases with zero real audio recordings committed.

### 6. Document all environment variables in `README.md`
- **Area:** `README.md`
- **Scope:** Add a concise configuration table documenting `GEMINI_API_KEY`, `GOOGLE_API_KEY` (fallback), `SAYRUN_GEMINI_MODEL` (default `gemini-2.5-flash`), and `SAYRUN_LIVE_MODEL` (default `gemini-live-1`).
- **Done when:** Every env var referenced in `src/sayrun/` is accurately documented with its default value.

### 7. Align `pyproject.toml` metadata with repository governance files
- **Area:** `pyproject.toml`
- **Scope:** Add `license = { file = "LICENSE" }` (or SPDX `Apache-2.0` once finalized), `[project.urls]` (`Repository`, `Issues`, `Security`), and update `.github/workflows/ci.yml` to install `.[dev]` instead of duplicating the dependency list.
- **Done when:** `pip install -e ".[dev]"` works locally and CI passes without duplicated package pins.

### 8. Add unit tests for `action_logger.py` redaction edge cases
- **Area:** `src/sayrun/observability/action_logger.py`, `tests/`
- **Scope:** Test `sanitize_proposed_action()` against multi-line text, empty strings, Unicode/Urdu typed text, and reasoning strings that repeat the typed text payload.
- **Done when:** Edge cases verify that `target.text` is replaced with `<redacted:N_chars>` and matching substrings in `reasoning` are redacted too.
