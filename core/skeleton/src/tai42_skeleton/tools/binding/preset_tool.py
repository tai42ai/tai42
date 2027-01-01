"""A preset as a live tool: how it makes its base's arguments of its caller's, and the output stage it carries."""

from __future__ import annotations

import copy
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from fastmcp.tools.base import Tool
from fastmcp.tools.tool_transform import TransformedTool
from pydantic import Field
from pydantic.json_schema import SkipJsonSchema
from tai42_contract.media_formats import ConversionLine
from tai42_contract.presets import PresetOutputStage
from tai42_contract.secrets import SecretValue
from tai42_kit.model_refusals import unknown_field_text

from tai42_skeleton.tools.tool_errors import ToolArgumentsRefusedError

type AuthoredArguments = Callable[[dict[str, Any], Mapping[str, Any], str | None], Awaitable[dict[str, Any]]]


class PresetTool(TransformedTool):
    """A preset over ``parent_tool``, whose hidden constants are its ``transform_args``.

    ``authored_arguments`` makes the base's arguments of a caller's object where ``parameters`` is an authored
    schema: that object is not the parent's arguments, so no signature derived from the parent describes it. It takes
    the object, then ``converted`` and ``owner`` as :meth:`base_arguments` does. ``maps_input`` says whether it does so
    by an input map, which alone reads ``converted``.
    ``stage`` is the preset's output stage, ``conversions`` the pairs of formats its caller's files are converted by.
    """

    authored_arguments: SkipJsonSchema[AuthoredArguments | None] = Field(default=None, exclude=True)
    maps_input: SkipJsonSchema[bool] = Field(default=False, exclude=True)
    stage: SkipJsonSchema[PresetOutputStage | None] = Field(default=None, exclude=True)
    conversions: SkipJsonSchema[list[ConversionLine]] = Field(default_factory=list[ConversionLine], exclude=True)

    @property
    def authored_input(self) -> bool:
        """Whether ``parameters`` is an authored schema."""
        return self.authored_arguments is not None

    async def base_arguments(
        self, arguments: Mapping[str, Any], converted: Mapping[str, Any], owner: str | None = None
    ) -> dict[str, Any]:
        """``parent_tool``'s arguments for a call of the preset with ``arguments``, refusing what it does not present.

        An argument the caller omits takes the default an authored schema gives it. A default of the parent's own stays
        the parent's to apply, which a direct call leaves unvalidated and a value handed on would not be.
        ``converted`` is what an input map reads as ``$converted``: the outcome of each converted file by its reference
        in ``arguments``; nothing is converted here. ``owner`` is the preset's owner where the caller has read it.
        """
        _refuse_unpresented_arguments(self, arguments)
        if self.authored_arguments is not None:
            given = dict(arguments)
            for name, schema in self.parameters.get("properties", {}).items():
                if name not in given and "default" in schema:
                    given[name] = copy.deepcopy(schema["default"])
            return await self.authored_arguments(given, converted, owner)
        return {**arguments, **{name: fixed_value_copy(hidden.default) for name, hidden in self.transform_args.items()}}


def base_tool_of(tool: Tool) -> Tool:
    """The tool under every preset of ``tool``: ``tool`` itself where it is no preset."""
    while isinstance(tool, PresetTool):
        tool = tool.parent_tool
    return tool


def fixed_value_copy(value: Any) -> Any:
    """A call's own copy of ``value``, which a preset fixes for every call, so a base that changes it changes no other.

    A :class:`SecretValue` leaf is immutable and refuses a copy, so it is the same object in the copy.
    """
    if isinstance(value, SecretValue):
        return value
    if isinstance(value, dict):
        return {key: fixed_value_copy(item) for key, item in value.items()}
    if isinstance(value, list):
        return [fixed_value_copy(item) for item in value]
    return copy.deepcopy(value)


def _refuse_unpresented_arguments(tool: PresetTool, arguments: Mapping[str, Any]) -> None:
    """Refuse ``arguments`` the preset ``tool`` does not present, or that lack one it requires.

    A preset with an authored input schema validates its caller's object itself, so it is left to it.
    """
    if tool.authored_input:
        return
    missing = [name for name in tool.parameters.get("required", []) if name not in arguments]
    unknown = [name for name in arguments if name not in tool.parameters.get("properties", {})]
    refusals = [f"{name}: Missing required argument" for name in missing]
    refusals += [unknown_field_text(name) for name in unknown]
    if refusals:
        raise ToolArgumentsRefusedError(tool.name, "; ".join(refusals))


__all__ = ["AuthoredArguments", "PresetTool", "base_tool_of", "fixed_value_copy"]
