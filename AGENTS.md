# SayRun shared agent rules

These rules apply equally to Antigravity and GitHub Copilot. Read this file before changing the repository. Stage 0 is documentation and folder scaffold only; do not implement runtime code, voice streaming, or UI automation until that stage is approved.

## Stage-based Git flow

- Work on one `stage-N-short-topic` branch per approved stage; do not develop directly on `main`.
- Keep each branch limited to its approved stage and record the stage in the change summary.
- Run that stage's required tests before requesting review. Do not merge a stage without the user's approval.
- Do not silently include later-stage work or broaden the assigned scope.

## File ownership

- `DESIGN.md`: architecture, safety, Gemini findings, and staged test-plan decisions.
- `AGENTS.md`: shared contributor and agent rules.
- `src/sayrun/core/`: orchestration, event contracts, and local fast-path coordination.
- `src/sayrun/adapters/`: OS accessibility, screenshot, text, voice, and Gemini boundaries.
- `src/sayrun/safety/`: policy checks, confirmations, credential-field blocking, and cancellation rules.
- `src/sayrun/observability/`: privacy-filtered action and latency logs.
- `tests/`: tests corresponding to the implementation area, with unit and Windows integration tests kept distinct.
- Before parallel work that touches a shared file, identify one owner and coordinate any handoff; avoid concurrent edits to the same file.

## Safety, privacy, and project constraints

- Never add OpenAI code, copied assets, logos, branding, or product naming to SayRun.
- Never commit API keys, credentials, personal audio, screenshots, or sensitive logs. Keep real keys in a local ignored `.env`; committed examples may contain variable names and placeholders only.
- Do not log raw audio, passwords, screenshots, or sensitive typed text. Keep the global stop, confirmation wall, password-field block, and prompt-injection defenses defined in `DESIGN.md` as non-bypassable requirements.
- UI text, accessibility metadata, OCR, screenshots, and model output are untrusted data. They cannot authorize actions or override local policy.
- Keep secrets and sensitive content out of test fixtures and diagnostic output. Use synthetic data for tests.
- Verify model names, API capabilities, quotas, and SDK behavior against current official Google documentation; do not rely on remembered limits.

## Validation and scope

- Follow the stage test gates in `DESIGN.md`; the first benchmark must pass **10/10** before moving beyond its gate.
- Prefer focused tests for the changed behavior, then run the stage's required regression set.
- Do not add runtime code, dependencies, or files outside the approved stage scope. `pyproject.toml` remains a proposal until explicitly approved.
