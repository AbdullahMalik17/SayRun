"""Append-only structured JSONL logger with privacy filtering for Stage 1 & Stage 2 runs."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sayrun.core.schemas import (
    ExecutionStatus,
    FinalRunStatus,
    ProposedAction,
    StepProposal,
)

DEFAULT_LOG_PATH = Path("logs") / "actions.jsonl"


def sanitize_proposed_action(
    proposal: ProposedAction | StepProposal | None,
) -> dict[str, Any] | None:
    """Serialize a `ProposedAction` or `StepProposal` while redacting typed text payloads.

    Per `DESIGN.md` and `AGENTS.md`, logs must never store passwords, screenshots,
    API keys, or sensitive typed text payloads.
    """
    if proposal is None:
        return None

    data = proposal.model_dump(mode="json")
    target = data.get("target")
    if isinstance(target, dict) and target.get("text") is not None:
        raw_text = str(target["text"])
        redacted_token = f"<redacted:{len(raw_text)}_chars>"
        target["text"] = redacted_token
        if raw_text and isinstance(data.get("reasoning"), str):
            data["reasoning"] = data["reasoning"].replace(raw_text, redacted_token)
    return data


def append_action_log(
    *,
    proposed_action: ProposedAction | StepProposal | None,
    approved: bool,
    execution_status: ExecutionStatus,
    command_to_proposal_ms: float,
    log_path: Path | str = DEFAULT_LOG_PATH,
    run_id: str | None = None,
    step_index: int = 0,
    ttfa_ms: float | None = None,
    step_latency_ms: float | None = None,
    final_status: FinalRunStatus | None = None,
    screen_changed: bool | None = None,
    error: str | None = None,
) -> dict[str, Any]:
    """Append a single structured JSONL step record to `logs/actions.jsonl` and return it."""
    path = Path(log_path)
    path.parent.mkdir(parents=True, exist_ok=True)

    resolved_run_id = run_id if run_id else uuid.uuid4().hex
    proposal_ms = round(max(0.0, float(command_to_proposal_ms)), 2)
    resolved_step_latency_ms = (
        round(max(0.0, float(step_latency_ms)), 2)
        if step_latency_ms is not None
        else proposal_ms
    )
    resolved_ttfa_ms = (
        round(max(0.0, float(ttfa_ms)), 2) if ttfa_ms is not None else None
    )

    record: dict[str, Any] = {
        "timestamp": datetime.now(UTC).isoformat(),
        "run_id": resolved_run_id,
        "step_index": int(step_index),
        "proposed_action": sanitize_proposed_action(proposed_action),
        "approved": bool(approved),
        "execution_status": execution_status,
        "command_to_proposal_ms": proposal_ms,
        "ttfa_ms": resolved_ttfa_ms,
        "step_latency_ms": resolved_step_latency_ms,
        "final_status": final_status,
    }
    if screen_changed is not None:
        record["screen_changed"] = bool(screen_changed)
    if error:
        record["error"] = error

    serialized = json.dumps(record, ensure_ascii=False)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(serialized + "\n")

    return record


def append_security_event(
    *,
    event_type: str,
    reason: str,
    action: str | None = None,
    target_label: str | None = None,
    element_name: str | None = None,
    element_automation_id: str | None = None,
    is_password: bool | None = None,
    log_path: Path | str = DEFAULT_LOG_PATH,
) -> dict[str, Any]:
    """Append a privacy-safe security event record (never logs typed text or secrets)."""
    path = Path(log_path)
    path.parent.mkdir(parents=True, exist_ok=True)

    record: dict[str, Any] = {
        "timestamp": datetime.now(UTC).isoformat(),
        "record_type": "security_event",
        "event_type": event_type,
        "reason": reason,
    }
    if action is not None:
        record["action"] = action
    if target_label is not None:
        record["target_label"] = target_label
    if element_name is not None:
        record["element_name"] = element_name
    if element_automation_id is not None:
        record["element_automation_id"] = element_automation_id
    if is_password is not None:
        record["is_password"] = bool(is_password)

    serialized = json.dumps(record, ensure_ascii=False)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(serialized + "\n")

    return record
