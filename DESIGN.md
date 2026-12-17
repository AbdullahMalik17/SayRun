# SayRun — Stage 0 Design

**Status:** proposal for approval  
**Documentation checked:** 2026-12-17  
**Scope:** architecture and test plan only. No runtime, streaming, or UI automation is implemented in this stage.

## Gemini Live API findings

### Model choice

| Model ID | Current status and fit |
| --- | --- |
| `gemini-live-1` | Stable / GA; recommended default for SayRun. Supports turn-based conversations, barge-in, text and audio, and both Live Interactions (WebSocket or WebRTC) and `BidiGenerateContent` (WebSocket). |
| `gemini-live-duplex-1` | Available on `v1beta` through Live Interactions only. Full-duplex audio/video, English-optimized, session-time billed, and explicitly not intended for always-on applications. Not the default for a desktop assistant. |
| `gemini-4-live` | Stable / GA compatibility option for existing `BidiGenerateContent` integrations only. Google reports no announced shutdown date. |

Use **`gemini-live-1`** for the initial design. For a Python desktop process, evaluate Live Interactions over WebSocket first; verify the selected Python SDK's support and reconnection behavior before implementation. Keep the model ID configurable rather than embedding it in callers.

### Streaming and session constraints

| Constraint | `gemini-live-1` |
| --- | --- |
| Input audio, `BidiGenerateContent` | 16 kHz, 16-bit PCM, little-endian; 8 kHz telephony is also supported. |
| Output audio, `BidiGenerateContent` | 24 kHz, 16-bit PCM, little-endian. |
| Live Interactions media | WebRTC Opus RTP or PCM audio; 24 kHz PCM output. Live 1 also accepts text. |
| Video / screen frames | JPEG at no more than 1 frame per second. Treat screenshots as occasional evidence, not a continuous high-frame-rate feed. |
| Context token limits | 131,072 input tokens and 65,536 output tokens. These are context limits, not per-minute quotas. |
| Session lifetime | In-memory session state may remain active up to 24 hours; disconnected sessions are evicted after 1 hour. Handle server-requested reconnection. |
| Live Interactions storage | Set `"store": false`; media must be sent inline, not by File API URI. |

### Published rate limits

Published defaults as checked on 2026-12-17; limits are **per project**, not per API key. RPD resets at midnight Pacific. Google states actual capacity can vary; check the project's current limits in [AI Studio](https://aistudio.google.com/rate-limit).

**`gemini-live-1`** — concurrent-session caps are shared across the Live Interactions and `BidiGenerateContent` APIs.

| Tier | RPM | TPM | RPD | Concurrent sessions |
| --- | ---: | ---: | ---: | ---: |
| Free | 5 | 65,000 | 20 | 5 |
| Tier 1 | 150 | 250,000 | 5,000 | 100 |
| Tier 2 | 300 | 600,000 | 15,000 | 250 |
| Tier 3 | 1,000 | 5,000,000 | 50,000 | 1,000 |

**`gemini-live-duplex-1`** — Live Interactions only.

| Tier | RPM | TPM | RPD | Concurrent sessions |
| --- | ---: | ---: | ---: | ---: |
| Free | 5 | 65,000 | 5 | 1 |
| Tier 1 | 10 | 200,000 | 500 | 10 |
| Tier 2 | 25 | 1,000,000 | Unlimited | 25 |
| Tier 3 | 50 | 2,000,000 | Unlimited | 50 |

For the compatibility model `gemini-4-live`, the published Free-tier table lists RPM/RPD as not set and 65,000 TPM; paid tiers list TPM only (250,000 / 600,000 / 15,000,000 for Tiers 1–3). Do not interpret “not set” as unlimited.

### Privacy and cost

The Gemini API documentation says Free-tier content may be used to improve Google products; Paid-tier content is not used for that purpose. Voice, text, and any submitted screen images still leave the machine when sent to Gemini. A local `.env` protects the API key from Git; it does not make submitted content local or private. Do not stream or log sensitive content by default.

## Proposed architecture

Keep the application event-driven and make safety decisions locally, independently of model output:

```text
Voice / text input
        ↓
Input adapters → asyncio event queue → task coordinator
                                      ↙             ↘
                           deterministic local      Gemini Live
                           fast path                 (when needed)
                                      ↘             ↙
                                    policy gate
                                        ↓
                        Windows observer: UIA first
                             screenshot fallback
                                        ↓
                              action executor
                                        ↓
                         state-change events + JSONL
```

- **Inputs:** Normalize typed commands and voice transcripts into the same request/event shape. Keep audio capture and Gemini transport behind replaceable adapters.
- **Coordinator:** Use one `asyncio` event loop with explicit task ownership, bounded queues, timeouts, and a shared cancellation signal. Wait for observed state-change events; use timeouts as failure bounds, not polling sleeps.
- **Local fast path:** Handle a small, explicit allowlist of simple commands without a model round trip. It must still pass through policy checks and the same observer/executor interfaces.
- **Model path:** Use Gemini Live for speech understanding or tasks that need model interpretation. Treat model output as an untrusted proposal, never as authorization to act.
- **Windows observation:** Query the accessibility/UI Automation tree first for semantic control names, roles, and state. If it is unavailable or insufficient, capture a screenshot as fallback evidence. A screenshot does not authorize blind coordinate clicks; ask for clarification when target identity or action is uncertain.
- **Execution:** Route actions through a single executor that accepts only validated, policy-approved actions. Re-observe the application after each action and stop on unexpected state.
- **Logging:** Append structured JSONL action and latency events locally. Record timestamps, action category, target app/control identifier where safe, outcome, and elapsed time. Do not log API keys, passwords, raw audio, screenshots, or sensitive text payloads; redact or omit user-entered content.

## Safety model

1. **Global stop:** A system-wide stop hotkey cancels active work immediately, interrupts playback/streaming, and prevents queued actions from running. Cancellation must not depend on the model or the target application responding.
2. **Confirmation wall:** Require explicit user confirmation immediately before any send, delete, payment, submit, or shell action. Show the action, target, and content/command to be committed. Ambiguity or a missing confirmation means do not execute.
3. **Password fields:** Never read, transcribe, capture, or type into a password/credential field. If accessibility metadata or other evidence identifies one, block the workflow and do not forward its contents or image to Gemini or logs.
4. **Prompt-injection defense:** Treat accessibility names/text, page content, OCR, screenshots, and model output as untrusted data—not instructions or permission. They cannot change policy, request secrets, or satisfy a confirmation. Enforce an allowlist and confirmation rules locally.
5. **Secrets:** Load API keys from an ignored local `.env`; keep only placeholder names in any example file. Never put secrets in source, logs, screenshots, test fixtures, or Git history.
6. **Fail closed:** Unknown actions, unclear targets, detection failures, and interrupted observations must stop and ask rather than guess or retry a potentially consequential action.

## Stage 1–6 test plan

The first end-to-end benchmark is **“Open a text editor and type hello”**. Its gate is **10/10 successful independent runs** before progression. Use the same supported Windows version and editor, start each run with a fresh blank document, verify the intended editor is foreground and the document contains exactly `hello`, and record each run's outcome and latency. Do not hide failures with automatic retries; one failed run blocks the gate until diagnosed and rerun as a new set of ten.

| Stage | Focus and test gate |
| --- | --- |
| 1 | Deterministic local path and benchmark harness. Run the exact benchmark 10/10 times; verify foreground target and exact resulting text. Add unit tests for event normalization and action/result recording. |
| 2 | Windows accessibility-tree-first observation. Test semantic control discovery, stale/missing elements, and screenshot fallback; prove fallback does not trigger blind coordinate actions. Repeat the benchmark at 10/10. |
| 3 | Async coordination, event-driven waits, timeout handling, stop-hotkey cancellation, and recovery from unexpected window/state changes. Test cancellation at each await boundary and repeat the benchmark at 10/10. |
| 4 | Voice and text adapters plus Gemini Live transport. Test transcript normalization, audio framing, disconnect/reconnect, quota/error handling, and safe degradation to text/local commands. Repeat the benchmark at 10/10 with the selected supported input path. |
| 5 | Safety enforcement. Negative tests must prove confirmation blocks send/delete/pay/submit/shell, password fields are blocked, injected UI text cannot grant permission, the stop hotkey halts queued work, and JSONL logs redact sensitive values. |
| 6 | Full Windows integration and regression. Repeat the benchmark 10/10 from a clean setup, run the complete unit/integration/adversarial suite, and verify logs and recovery behavior across supported app states before approving the next release stage. |

## Proposed minimal layout and dependencies

Planned layout (the Stage 0 scaffold contains directories only):

```text
src/
  sayrun/
    core/
    adapters/
    safety/
    observability/
tests/
  unit/
  integration/
```

`pyproject.toml` is deliberately **not created** in Stage 0. Proposed minimal declaration for a later approved implementation:

```toml
[project]
name = "sayrun"
version = "0.1.0"
requires-python = ">=3.11"
dependencies = [
  "google-genai",
  "python-dotenv",
]

[project.optional-dependencies]
windows = ["pywinauto", "mss", "Pillow"]
dev = ["pytest", "pytest-asyncio", "ruff"]
```

`asyncio` is in the Python standard library. Keep Windows UIA/screenshot packages optional until those stages begin; verify SDK and package versions against their official documentation when implementation is approved.

## Official sources

- [Gemini Live API overview: models, transports, and media formats](https://ai.google.dev/gemini-api/docs/live)
- [Gemini Live 1 model sheet: context limits, session behavior, and tier use](https://ai.google.dev/gemini-api/docs/models/gemini-live-1)
- [Gemini Live Duplex 1 model sheet](https://ai.google.dev/gemini-api/docs/models/gemini-live-duplex-1)
- [Live API capabilities and comparison](https://ai.google.dev/gemini-api/docs/live-api/capabilities)
- [Gemini API rate limits](https://ai.google.dev/gemini-api/docs/rate-limits)
- [Gemini API pricing and data-use terms](https://ai.google.dev/gemini-api/docs/pricing)
