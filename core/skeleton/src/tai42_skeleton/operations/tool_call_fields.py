"""The fields every request to call a tool by its name carries, whichever door it enters by."""

from __future__ import annotations

from pydantic import BaseModel, Field


class ToolCallFields(BaseModel):
    """The tool a request calls and the arguments it gives."""

    tool_name: str = Field(min_length=1, description="Registered tool name.")
    arguments: dict[str, object] = Field(default_factory=dict, description="Tool keyword arguments.")


__all__ = ["ToolCallFields"]
