"""What a client-tool handle hands its engine of one run of a tool.

A result that holds a media block and is no error is handed as its MCP content, the one form both
branches of the handle hand it in; any other result as the value ``run_tool`` makes of it. A secret
is masked in either. What the handle cannot hand is refused as a model-visible
:class:`~tai42_contract.tools.ClientToolError`: a result no JSON encoder can render, and, on the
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

from tai42_skeleton.tools.binding.transformed_run import TransformedRun
from tai42_skeleton.tools.run_value import ToolResultEncodingError, _child_path, tool_run_value


def _client_value(tool_name: str, value: Any, path: str = "$") -> Any:
    """``value``'s run value (:func:`tool_run_value`), its encoding refusal the model-visible error.

    ``path`` is ``value``'s place in the whole return, so the refusal names the place there.
    """
    try:
        return tool_run_value(tool_name, value, path)
    except ToolResultEncodingError as exc:
        raise ClientToolError(tool_name, str(exc)) from exc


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
    _client_value(tool_name, content)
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


def _checked_part(tool_name: str, part: Any, path: str) -> Any:
    """The run value of ``part`` of a return, ``path`` its place there, refused where a media block is nested in it.

    A whole MCP result's blocks are its own and are not read for a nested block.
    """
    value = _client_value(tool_name, part, path)
    if not _is_whole_result(part):
        nested = _nested_media_content_path(part, path)
        if nested is not None:
            raise ClientToolError(
                tool_name,
                f"tool {tool_name!r} produced a result with a media content block nested at {nested}: "
                "a media content block is returned alone or as an item of a list",
            )
    return value


def _handed_media_return(tool: Tool, result: Any) -> list[ContentBlock]:
    """The MCP content the tool's conversion makes of a media return, each other item of it checked first."""
    if isinstance(result, (list, tuple)):
        for index, item in enumerate(result):
            if not _is_media(item):
                _checked_part(tool.name, item, f"$[{index}]")
    return _handed_content(tool.name, tool.convert_result(mask_secrets(result)).content)


def handed_function_result(tool: Tool, result: Any) -> Any:
    """What the handle hands of the function tool ``tool``'s body return ``result``, a park signal excepted.

    A media return (a media block, alone or as an item of a list or tuple) is handed as the content
    the tool's conversion makes of it, masked; a returned ``ToolResult`` as its content where that
    holds a media and it is no error. Any other return is handed as its run value, masked. A media
    content block nested in a part of the return is refused, naming its place.
    """
    if isinstance(result, ToolResult):
        value = _client_value(tool.name, result)
        content = _media_content(tool.convert_result(result))
        return mask_secrets(value) if content is None else _handed_content(tool.name, content)
    if _is_media(result) or (isinstance(result, (list, tuple)) and any(_is_media(item) for item in result)):
        return _handed_media_return(tool, result)
    return mask_secrets(_checked_part(tool.name, result, "$"))


def handed_transformed_result(tool_name: str, run: TransformedRun) -> Any:
    """What the handle hands of the transformed tool ``tool_name``'s ``run``, a park signal excepted.

    The content the run made where it holds a media and is no error, else the run's value, masked.
    """
    content = _media_content(run.result)
    if content is not None:
        return _handed_content(tool_name, content)
    return mask_secrets(_client_value(tool_name, run.value))


__all__ = ["handed_function_result", "handed_transformed_result"]
