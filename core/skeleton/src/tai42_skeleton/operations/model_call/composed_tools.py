"""The tools a model call's arguments name: each literal name of its ``tools`` and the base tool of each preset."""

from __future__ import annotations

from typing import Any

from pydantic import ValidationError
from tai42_contract.sessions import is_tool_pattern
from tai42_contract.tools import ComposedToolRef
from tai42_kit.model_refusals import refusals_text

from tai42_skeleton.operations.model_call.input import ModelCallArguments, ToolsReach


def literal_tool_names(tools: ToolsReach | None) -> list[tuple[int, str]]:
    """Each entry of ``tools`` that names one tool, with its place; a pattern and ``"all-readable"`` name none."""
    if tools is None or tools == "all-readable":
        return []
    return [(place, entry) for place, entry in enumerate(tools) if not is_tool_pattern(entry)]


def composed_tools(kwargs: dict[str, Any]) -> list[ComposedToolRef]:
    """The model call's declared tool references: what ``kwargs`` names, each preset with the kwargs it binds.

    ``kwargs`` off the arguments' shape raise ``ValueError`` naming the place and quoting no value.
    """
    given = {key: kwargs[key] for key in ("tools", "presets") if key in kwargs}
    try:
        named = ModelCallArguments.model_validate(given)
    except ValidationError as exc:
        raise ValueError(refusals_text(ModelCallArguments, exc, given=given)) from exc
    return [
        *(ComposedToolRef(name=name, site=f"tools[{place}]") for place, name in literal_tool_names(named.tools)),
        *(
            ComposedToolRef(name=preset.base_tool, site=f"presets[{place}]", tool_kwargs=preset.fixed_kwargs)
            for place, preset in enumerate(named.presets or [])
        ),
    ]


__all__ = ["composed_tools", "literal_tool_names"]
