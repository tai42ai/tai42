"""The check that a tool fits a conversion: the formats are two offered ones, it takes the file and it gives the format.

A conversion for everyone also asks that everyone may run the tool. Each refusal is a
:class:`~tai42_skeleton.operations.errors.BadRequestError` in one sentence, with the member of the
declaration it is about as ``field``.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from tai42_contract.connectors.types import CustomConnectorRecord
from tai42_contract.media_formats import MediaConversionDeclare
from tai42_contract.ownership import EVERYONE
from tai42_kit.utils.data.json_schema_util.schema_places import referenced_place

from tai42_skeleton.app import instance
from tai42_skeleton.media_formats.formats import TEXT_FORMAT, format_label, offered_formats
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.operations.owned_tools import record_behind
from tai42_skeleton.tools.adapters.mcp_tool_to_func import build_output_schema

if TYPE_CHECKING:
    from fastmcp.tools import Tool


async def check_fit(declared: MediaConversionDeclare, *, for_everyone: bool) -> str:
    """The argument of the declared tool that takes the file, once the tool fits the declared conversion.

    ``for_everyone`` says that the conversion goes in the list for everyone. Raises ``BadRequestError``
    where the tool does not fit, and :class:`~tai42_skeleton.tools.binding.errors.UnknownToolError` for a
    name no tool is registered under.
    """
    _refuse_formats(declared)
    tool = await instance.app.tools.get_tool(declared.tool)
    file_argument = _file_argument(declared, tool)
    _refuse_another_output(declared, tool)
    if for_everyone:
        await check_everyone_may_run(declared.tool)
    return file_argument


async def check_everyone_may_run(tool_name: str) -> None:
    """Refuse ``tool_name`` where the preset or the custom connector behind it is not shared with everyone."""
    behind = await record_behind(tool_name)
    if behind is None:
        return
    key, record = behind
    if record.shared_with != EVERYONE:
        name = record.name if isinstance(record, CustomConnectorRecord) else key
        raise _refusal(f"Share {name} with everyone first: this conversion is for everyone.", "tool")


def _refusal(sentence: str, field: str) -> BadRequestError:
    return BadRequestError(sentence, extra={"field": field})


def _refuse_formats(declared: MediaConversionDeclare) -> None:
    offered = {each.format for each in offered_formats()}
    for field, media_format in (("from_format", declared.from_format), ("to_format", declared.to_format)):
        if media_format not in offered:
            raise _refusal(f"{format_label(media_format)} is not a format this deployment accepts.", field)
    if declared.from_format == declared.to_format:
        raise _refusal("The two formats are the same.", "to_format")


def _file_argument(declared: MediaConversionDeclare, tool: Tool) -> str:
    """The string argument of ``tool`` that takes the file: the one named, or the only one there is."""
    properties: Mapping[str, Any] = tool.parameters.get("properties", {})
    platforms = instance.app._tool_binding.platform_arguments(tool)
    inputs = [
        name
        for name, schema in properties.items()
        if name not in platforms and _takes_any_string(tool.parameters, schema)
    ]
    named = declared.file_argument
    if named is not None and named not in inputs:
        raise _refusal(f"{declared.tool} has no string input named {named}.", "file_argument")
    if named is None and not inputs:
        raise _refusal(f"{declared.tool} has no string input for the file.", "tool")
    if named is None and len(inputs) > 1:
        raise _refusal(f"Name which of {', '.join(inputs)} gets the file.", "file_argument")
    file_argument = inputs[0] if named is None else named
    others = [name for name in tool.parameters.get("required", []) if name != file_argument]
    if others:
        raise _refusal(f"{declared.tool} also requires {', '.join(others)}, and it is given only the file.", "tool")
    return file_argument


def _takes_any_string(root: dict[str, Any], schema: Any) -> bool:
    """Whether ``schema``, a part of ``root``, is a string's, null beside it or not, that lists no fixed values."""
    if not isinstance(schema, Mapping) or "enum" in schema or "const" in schema:
        return False
    if "$ref" in schema:
        return _takes_any_string(root, referenced_place(root, schema["$ref"]))
    options = schema.get("anyOf") or schema.get("oneOf")
    if options:
        stated = [option for option in options if option != {"type": "null"}]
        return bool(stated) and all(_takes_any_string(root, option) for option in stated)
    kinds = schema.get("type")
    return kinds == "string" or (isinstance(kinds, list) and set(kinds) - {"null"} == {"string"})


def _refuse_another_output(declared: MediaConversionDeclare, tool: Tool) -> None:
    """Refuse a tool that states an output other than the to-format's: a string for text, none for any other."""
    output = build_output_schema(tool.to_mcp_tool())
    if not output:
        return
    given = format_label(declared.to_format)
    if declared.to_format != TEXT_FORMAT:
        raise _refusal(f"{declared.tool} does not give {given}: it states a result that is not a file.", "tool")
    if not _is_string(output):
        raise _refusal(f"{declared.tool} does not give {given}: it states a result that is not a string.", "tool")


def _is_string(output: dict[str, Any]) -> bool:
    stated = referenced_place(output, output["$ref"]) if "$ref" in output else output
    return isinstance(stated, Mapping) and stated.get("type") == "string"


__all__ = ["check_everyone_may_run", "check_fit"]
