"""Append-only structured JSONL logger with privacy filtering for Stage 1 actions."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sayrun.core.schemas import ExecutionStatus, ProposedAction

DEFAULT_LOG_PATH = Path("logs") / "actions.jsonl"


def sanitize_proposed_action(proposal: ProposedAction | None) -> dict[str, Any] | None:
    """Serialize a `ProposedAction` while redacting raw user-typed text payloads.

    Per `DESIGN.md` and `AGENTS.md`, logs must never store passwords, screenshots,
    API keys, or sensitive typed text payloads.
    """
    if proposal is None:
        return None

    data = proposal.model_dump(mode="json")
    target = data.get("target")
    if isinstance(target, dict) and target.get("text") is not None:
        raw_text = str(target["text"])
        target["text"] = f"<redacted:{len(raw_text)}_chars>"
    return data


def append_action_log(
    *,
    proposed_action: ProposedAction | None,
    approved: bool,
    execution_status: ExecutionStatus,
    command_to_proposal_ms: float,
    log_path: Path | str = DEFAULT_LOG_PATH,
    error: str | None = None,
) -> dict[str, Any]:
    """Append a single structured JSONL record to `logs/actions.jsonl` and return it."""
    path = Path(log_path)
    path.parent.mkdir(parents=True, exist_ok=True)

    record: dict[str, Any] = {
        "timestamp": datetime.now(UTC).isoformat(),
        "proposed_action": sanitize_proposed_action(proposed_action),
        "approved": bool(approved),
        "execution_status": execution_status,
        "command_to_proposal_ms": round(max(0.0, float(command_to_proposal_ms)), 2),
    }
    if error:
        record["error"] = error

    serialized = json.dumps(record, ensure_ascii=False)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(serialized + "\n")

    return record
