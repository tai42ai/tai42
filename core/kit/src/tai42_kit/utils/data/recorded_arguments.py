"""A tool call's arguments as a record of the call holds them: each secret one wrapped.

A record is written from what these functions return; the call itself runs on the arguments as given.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from tai42_contract.secrets import SECRET_PLACEHOLDER, SecretValue, mask_secrets

from tai42_kit.utils.data.json_schema_util.argument_schema import ArgumentSchema, PlaceReading

if TYPE_CHECKING:
    from fastmcp.tools import Tool


def recorded_arguments(arguments: Any, schema: ArgumentSchema) -> Any:
    """``arguments`` with every value ``schema`` marks a secret wrapped in a :class:`SecretValue`.

    Where ``schema`` marks a place, a value it cannot tell from that secret is wrapped too: one of another
    shape than the object or list that holds the place, and one beside it that the schema says nothing of.
    ``None`` and a value already wrapped stay as they are. The input is never mutated, and is itself the
    answer where ``schema`` marks nothing.
    """
    root = schema.arguments()
    return _recorded(arguments, schema, root) if schema.marks_a_secret(root) else arguments


def recorded_tool_arguments(arguments: dict[str, Any], tool: Tool | None) -> dict[str, Any]:
    """The ``arguments`` of a call of ``tool`` as :func:`recorded_arguments` gives them by its input schema.

    ``None`` is a name of no tool: no schema says what its arguments are, so they are recorded as given.
    """
    return arguments if tool is None else recorded_arguments(arguments, ArgumentSchema(tool.parameters))


def _recorded(value: Any, schema: ArgumentSchema, reading: PlaceReading) -> Any:
    """``value`` as recorded, ``reading`` what the schema says of its place, in arguments that hold a marked one."""
    if value is None or isinstance(value, SecretValue):
        return value
    if reading.secret or reading.text is None:
        return SecretValue(value)
    if not schema.marks_a_secret(reading):
        return value
    if isinstance(value, Mapping):
        return {key: _recorded(child, schema, schema.below(reading, str(key))) for key, child in value.items()}
    if isinstance(value, (list, tuple)):
        return [_recorded(child, schema, schema.below(reading, index)) for index, child in enumerate(value)]
    return SecretValue(value)


def recorded_arguments_text(text: str, schema: ArgumentSchema) -> str:
    """The JSON ``text`` of a call's arguments, each secret of :func:`recorded_arguments` as the placeholder.

    A text that is no JSON is the placeholder whole. ``text`` is itself the answer where ``schema`` marks nothing.
    """
    if not schema.marks_a_secret(schema.arguments()):
        return text
    try:
        arguments = json.loads(text)
    except ValueError:
        return SECRET_PLACEHOLDER
    return json.dumps(mask_secrets(recorded_arguments(arguments, schema)))


__all__ = ["recorded_arguments", "recorded_arguments_text", "recorded_tool_arguments"]
