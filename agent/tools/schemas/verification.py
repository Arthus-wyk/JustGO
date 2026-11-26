"""Typed input and business output for tool verification."""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict

from agent.tools.schemas.inputs import ToolInput


class VerifyLastToolResultInput(ToolInput):
    tool_name: str
    arguments: dict[str, Any]
    result_text: str


class VerifyLastToolResultOutput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    verification: dict[str, Any]
