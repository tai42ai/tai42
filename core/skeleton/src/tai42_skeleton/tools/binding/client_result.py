"""What a client-tool handle hands its engine of one run of a tool.

A result that holds a media block and is no error is handed as its MCP content, the one form both
branches of the handle hand it in; any other result as the value ``run_tool`` makes of it. A secret
is masked in either. What the handle cannot hand is refused as a model-visible
:class:`~tai42_contract.tools.ClientToolError`: a content no JSON encoder can render, and, on the
function branch, a media nested inside a value, which the tool's conversion would write as text.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import fields, is_dataclass
from typing import Any

import orjson
from fastmcp.tools.base import Tool, ToolResult
from mcp.types import CallToolResult, ContentBlock
from pydantic import BaseModel
from tai42_contract.secrets import mask_secrets
from tai42_contract.tools import ClientToolError
from tai42_kit.media import MediaBlock, MediaContent, holds_media_content

from tai42_skeleton.tools.binding.preset_tool import PresetTool
from tai42_skeleton.tools.run_value import ToolResultEncodingError, _child_path, tool_run_value


def _is_media(value: Any) -> bool:
    """Whether ``value`` is a media block the tool's conversion makes a content block of."""
    return isinstance(value, MediaBlock | MediaContent)


def _media_content(result: ToolResult) -> list[ContentBlock] | None:
    """``result``'s MCP content where it holds a media block and ``result`` is no error, else ``None``."""
    if not result.is_error and holds_media_content(result.content):
        return result.content
    return None


def _handed_content(tool_name: str, content: list[ContentBlock]) -> list[ContentBlock]:
    """``content``, refused where no JSON encoder can render it."""
    try:
        tool_run_value(tool_name, content)
    except ToolResultEncodingError as exc:
        raise ClientToolError(tool_name, str(exc)) from exc
    return content


def _json_children(value: Any, path: str) -> Iterator[tuple[Any, str]]:
    """Each value ``value``'s JSON holds directly, with its place: a mapping's values, a sequence's items, a field."""
    if isinstance(value, dict):
        for key, item in value.items():
            yield item, _child_path(path, key)
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            yield item, f"{path}[{index}]"
    elif isinstance(value, BaseModel):
        for name, field in type(value).model_fields.items():
            if not field.exclude:
                yield getattr(value, name), f"{path}.{name}"
    elif is_dataclass(value) and not isinstance(value, type):
        for field in fields(value):
            yield getattr(value, field.name), f"{path}.{field.name}"


def _walk_nested_media_content(value: Any, path: str) -> str | None:
    """The place of the first :data:`MediaContent` block nested in ``value``, ``value`` itself not counted."""
    for child, child_path in _json_children(value, path):
        if isinstance(child, MediaContent):
            return child_path
        hit = _walk_nested_media_content(child, child_path)
        if hit is not None:
            return hit
    return None


def _nested_media_content_path(value: Any, path: str) -> str | None:
    """The place of the first :data:`MediaContent` block nested in ``value``, ``value`` itself not counted.

    Decided by one C encode first: ``orjson`` encodes no pydantic model, so an encode that succeeds
    proves ``value`` holds no content block; any refusal runs the walk, whose answer is the result.
    """
    try:
        orjson.dumps(value)
    except TypeError:
        return _walk_nested_media_content(value, path)
    return None


def _is_whole_result(value: Any) -> bool:
    """Whether ``value`` is a whole MCP result: a ``ToolResult``, or a result marked an error."""
    return isinstance(value, ToolResult) or (isinstance(value, CallToolResult) and value.isError)


def _refuse_nested_media(tool_name: str, part: Any, path: str) -> None:
    """Refuse a media content block nested in ``part`` of a return, ``path`` its place there.

    A whole MCP result's blocks are its own and are not read for a nested block.
    """
    if _is_whole_result(part):
        return
    nested = _nested_media_content_path(part, path)
    if nested is not None:
        raise ClientToolError(
            tool_name,
            f"tool {tool_name!r} produced a result with a media content block nested at {nested}: "
            "a media content block is returned alone or as an item of a list",
        )


def _is_media_return(returned: Any) -> bool:
    """Whether ``returned`` is a media block, alone or as an item of a list or tuple."""
    return _is_media(returned) or (isinstance(returned, (list, tuple)) and any(_is_media(item) for item in returned))


def _refuse_nested_media_of_a_return(tool_name: str, returned: Any) -> None:
    """Refuse a media content block nested in a function's return ``returned``, or in an item beside a media."""
    if not _is_media_return(returned):
        _refuse_nested_media(tool_name, returned, "$")
    elif isinstance(returned, (list, tuple)):
        for index, item in enumerate(returned):
            if not _is_media(item):
                _refuse_nested_media(tool_name, item, f"$[{index}]")


def _returned_content(tool: Tool, returned: Any) -> list[ContentBlock] | None:
    """The MCP content of ``returned``, the return of ``tool``'s body, where it holds a media and is no error.

    Made by the conversion of the function at the bottom of ``tool``. ``None`` where a preset's output map made the
    answer a value of its own.
    """
    while isinstance(tool, PresetTool):
        if tool.stage is not None and tool.stage.output_map is not None:
            return None
        tool = tool.parent_tool
    if isinstance(returned, ToolResult):
        return _media_content(tool.convert_result(returned))
    return tool.convert_result(mask_secrets(returned)).content if _is_media_return(returned) else None


def handed_result(tool: Tool, returned: Any, value: Any) -> Any:
    """What the handle hands of a run of ``tool`` whose body returned ``returned``, a park signal excepted.

    A media return (a media block, alone or as an item of a list or tuple) is handed as the content the
    function's conversion makes of it, masked; a returned ``ToolResult`` as its content where that holds a media and
    it is no error. Any other return is handed as ``value``, the run's value, masked. A media content block nested in
    a part of a function tool's return is refused, naming its place.
    """
    if not isinstance(tool, PresetTool):
        _refuse_nested_media_of_a_return(tool.name, returned)
    content = _returned_content(tool, returned)
    return mask_secrets(value) if content is None else _handed_content(tool.name, content)


__all__ = ["handed_result"]
