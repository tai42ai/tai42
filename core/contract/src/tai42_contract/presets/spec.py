"""The preset spec: a base tool bound to fixed kwargs under a name, and the law its name follows."""

from __future__ import annotations

from typing import Any, Final

from pydantic import BaseModel, ConfigDict, Field

from tai42_contract.tools.name_limit import TOOL_NAME_MAX_LEN

#: The preset-name law: a preset name becomes a live tool name and a ``{name}`` path segment.
PRESET_NAME_PATTERN: Final[str] = rf"^[A-Za-z0-9_-]{{1,{TOOL_NAME_MAX_LEN}}}$"


class PresetSpec(BaseModel):
    """A base tool bound to fixed kwargs, bound as one more tool of the run that carries it.

    ``name`` follows :data:`PRESET_NAME_PATTERN`. A base tool that interprets its fixed kwargs as a
    nested document carries that document opaquely here.
    """

    model_config = ConfigDict(extra="forbid")

    name: str = Field(pattern=PRESET_NAME_PATTERN)
    description: str = ""
    base_tool: str
    fixed_kwargs: dict[str, Any] = Field(default_factory=dict)
