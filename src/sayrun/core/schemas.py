"""Pydantic schemas and strict validation contracts for Stage 1 single actions."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

ActionType = Literal["click", "type", "press_key", "open_app"]
RiskLevel = Literal["low", "medium", "high"]
ExecutionStatus = Literal[
    "executed",
    "denied",
    "execution_failed",
    "proposal_failed",
    "blocked_by_policy",
]


class ActionTarget(BaseModel):
    """Structured target specification for a single proposed action."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False)

    label: str = Field(
        min_length=1,
        max_length=200,
        description="Human-readable description of the UI element or application target.",
    )
    app_name: str | None = Field(
        default=None,
        description="Executable name for open_app (e.g., 'notepad.exe').",
    )
    x: int | None = Field(
        default=None,
        ge=0,
        le=32767,
        description="Horizontal coordinate in captured screenshot pixel space for click/type.",
    )
    y: int | None = Field(
        default=None,
        ge=0,
        le=32767,
        description="Vertical coordinate in captured screenshot pixel space for click/type.",
    )
    text: str | None = Field(
        default=None,
        max_length=2000,
        description="Literal text to type when action is 'type'.",
    )
    key: str | None = Field(
        default=None,
        max_length=64,
        description="Single key or chord (e.g., 'enter', 'tab', 'ctrl+s') when action is 'press_key'.",
    )

    @model_validator(mode="after")
    def _validate_non_blank_label(self) -> ActionTarget:
        if not self.label.strip():
            raise ValueError("target.label must not be blank.")
        return self


class ProposedAction(BaseModel):
    """Strictly structured single action proposal returned by Gemini."""

    model_config = ConfigDict(extra="forbid")

    action: ActionType = Field(
        description="Single action kind: click, type, press_key, or open_app."
    )
    target: ActionTarget = Field(
        description="Target details required to execute the action safely."
    )
    reasoning: str = Field(
        min_length=1,
        max_length=1000,
        description="Brief explanation of why this action fulfills the user's command.",
    )
    risk_level: RiskLevel = Field(
        description="Estimated risk level of the proposed action: low, medium, or high."
    )

    @model_validator(mode="after")
    def _validate_action_requirements(self) -> ProposedAction:
        if not self.reasoning.strip():
            raise ValueError("reasoning must not be blank.")

        if self.action == "click":
            if self.target.x is None or self.target.y is None:
                raise ValueError("click action requires non-null integer target.x and target.y.")
        elif self.action == "type":
            if self.target.text is None or len(self.target.text) == 0:
                raise ValueError("type action requires non-empty target.text.")
            if (self.target.x is None) != (self.target.y is None):
                raise ValueError("type action coordinates must provide both target.x and target.y or neither.")
        elif self.action == "press_key":
            if self.target.key is None or not self.target.key.strip():
                raise ValueError("press_key action requires non-empty target.key.")
        elif self.action == "open_app" and (
            self.target.app_name is None or not self.target.app_name.strip()
        ):
            raise ValueError("open_app action requires non-empty target.app_name.")

        return self


@dataclass(frozen=True, slots=True)
class ScreenCapture:
    """Downscaled DPI-aware screenshot and coordinate mapping metadata."""

    jpeg_bytes: bytes
    image_width: int
    image_height: int
    origin_left: int
    origin_top: int
    physical_width: int
    physical_height: int

    def to_screen_coords(self, image_x: int, image_y: int) -> tuple[int, int]:
        """Map downscaled screenshot pixel coordinates back to physical screen coordinates."""
        if self.image_width <= 0 or self.image_height <= 0:
            raise ValueError("Invalid screenshot dimensions.")
        if not (0 <= image_x < self.image_width and 0 <= image_y < self.image_height):
            raise ValueError(
                f"Target coordinates ({image_x}, {image_y}) are outside screenshot bounds "
                f"({self.image_width}x{self.image_height})."
            )
        scale_x = self.physical_width / self.image_width
        scale_y = self.physical_height / self.image_height
        screen_x = self.origin_left + round(image_x * scale_x)
        screen_y = self.origin_top + round(image_y * scale_y)
        max_x = self.origin_left + max(self.physical_width - 1, 0)
        max_y = self.origin_top + max(self.physical_height - 1, 0)
        return (
            min(max(screen_x, self.origin_left), max_x),
            min(max(screen_y, self.origin_top), max_y),
        )
