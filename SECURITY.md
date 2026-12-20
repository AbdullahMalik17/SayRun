# Security Policy

SayRun executes desktop actions on Windows based on untrusted inputs (model proposals, screen captures, UI Automation metadata, and audio transcripts). Security and user safety are core design constraints, not optional features.

## Reporting a Vulnerability

Please **do not** report security vulnerabilities, safety-gate bypasses, or credential-leak issues in a public GitHub issue.

Instead, report privately using **GitHub Security Advisories** ("Report a vulnerability" in the repository's **Security** tab):

https://github.com/AbdullahMalik17/SayRun/security/advisories/new

Please include:

- A concise summary of the vulnerability or safety-gate bypass.
- Steps to reproduce using **synthetic data only** (do not send real API keys, passwords, banking screenshots, or personal audio).
- Affected branch, commit, or version (`pyproject.toml` version and OS/Python version).
- Impact assessment (for example, confirmation-wall bypass, password-field leak, or prompt injection leading to unintended action execution).

We will acknowledge reports as quickly as possible and coordinate a fix before public disclosure.

## Non-Bypassable Safety Boundaries

SayRun enforces all safety decisions **locally in Python**. Model outputs, screenshots, OCR, and UI Automation metadata are treated as **untrusted data** and may never authorize an action or override local policy.

1. **Global Kill Switch (`Ctrl+Alt+X`)** — `src/sayrun/safety/kill_switch.py` runs a dedicated `pynput` daemon thread that trips shared sync/async stop events to halt queued and in-flight actions.
2. **Deterministic Policy & Confirmation Wall** — `src/sayrun/safety/policy.py` and `src/sayrun/safety/confirmation.py` classify every proposed action locally, independent of the model's reported `risk_level`. High-risk categories (destructive keywords, shell/terminal executables, deletion shortcuts) require explicit user confirmation; unknown apps are blocked by the allowlist.
3. **`IsPassword` & Credential-Field Hard Block** — `src/sayrun/safety/password_guard.py` checks Windows UI Automation `CurrentIsPassword` and credential indicators (password, PIN, OTP, 2FA, secret, token, CVV, SSN) before typing. Matches raise `PasswordFieldBlockedError` and abort execution.
4. **Prompt-Injection Defense** — `src/sayrun/safety/prompt_guard.py` wraps screen/UI metadata as untrusted data so on-screen instructions cannot alter policy or satisfy confirmations.
5. **Privacy-Filtered Logging** — `src/sayrun/observability/action_logger.py` redacts typed text payloads in `logs/actions.jsonl` and never intentionally stores raw audio, passwords, or screenshots.

## Safe Usage Reminders

- **Never commit `.env` or API keys.** Keep `GEMINI_API_KEY` (and optional `GOOGLE_API_KEY`) only in a local ignored `.env` file or environment variable. CI runs `gitleaks` on every push and pull request.
- **Do not run SayRun with sensitive windows open.** Close banking tabs, password managers, authenticator apps, email/messaging apps containing private codes, and `.env` editors before starting a session.
- **Keep SayRun scoped to test apps while developing.** The default `open_app` allowlist only permits `notepad.exe`. Do not add high-risk applications (shells, browsers, payment tools) to the allowlist without explicit security review.
- **Review logs before sharing.** Although `logs/actions.jsonl` redacts typed text, always inspect logs and recordings before posting them in issues or pull requests.

## Supported Versions

| Branch / Version | Security Fixes |
| --- | --- |
| `main` / latest `stage-*` release branch (`0.2.x`) | Supported |
| Older stage branches | Unsupported |
