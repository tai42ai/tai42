"""The adapter that binds platform tools, and presets over them, to a model loop by name.

A handle is a ``StructuredTool`` of the tool's name whose arguments are an open object: the call
its caller gives, ``call(name, arguments)``, validates them. The handle returns the call's result.
A result that is MCP content holding a media block (:func:`~tai42_kit.media.holds_media_content`)
is carried block by block, in its order: a text as the library's text block, an image or an
embedded resource as its image or file block, a resource link as a text block of its JSON. Such
content holding an audio block raises :class:`UncarriedMediaResultError`: the library's tool path
carries no audio block in a tool message, turning it into JSON text. A call that raises
:class:`~tai42_contract.tools.ClientToolError` raises a ``ToolException`` with the error's text,
which :func:`on_error` hands the library's ``ToolErrorMiddleware`` as an error tool message; every
other exception leaves the handle as it is.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Awaitable, Callable, Iterable
from typing import Any

from langchain.agents.middleware import ToolCallRequest
from langchain_core.messages.content import (
    FileContentBlock,
    ImageContentBlock,
    TextContentBlock,
    create_file_block,
    create_image_block,
    create_text_block,
)
from langchain_core.tools import StructuredTool, ToolException
from mcp.types import AudioContent, ContentBlock, ImageContent, ResourceLink, TextContent, TextResourceContents
from pydantic_core import to_jsonable_python
from tai42_contract.presets import PresetSpec
from tai42_contract.tools import ClientToolError

from tai42_kit.media import holds_media_content

__all__ = [
    "DuplicateToolNameError",
    "ToolCall",
    "UncarriedMediaResultError",
    "check_unique_tool_names",
    "on_error",
    "platform_tool_handle",
    "preset_arguments_schema",
    "preset_tool_handle",
]

#: The call a handle runs: the tool's name and the model's arguments, answered with the tool's result.
ToolCall = Callable[[str, dict[str, Any]], Awaitable[Any]]

_OPEN_ARGUMENTS: dict[str, Any] = {"type": "object"}


class DuplicateToolNameError(ValueError):
    """Two names a loop binds are one."""

    def __init__(self, name: str) -> None:
        """Name the tool name bound twice."""
        self.name = name
        super().__init__(f"duplicate tool name {name}")


class UncarriedMediaResultError(ValueError):
    """A tool answered a media kind the model loop carries no content block for in a tool message."""

    def __init__(self, tool: str, kind: str) -> None:
        """Name the tool and the kind of media it answered."""
        self.tool = tool
        self.kind = kind
        super().__init__(f"tool {tool} answered {kind}: the model loop carries no {kind} block in a tool message")


def check_unique_tool_names(names: Iterable[str]) -> None:
    """Raise :class:`DuplicateToolNameError` for the first name of ``names`` that an earlier one already holds."""
    seen: set[str] = set()
    for name in names:
        if name in seen:
            raise DuplicateToolNameError(name)
        seen.add(name)


def on_error(exc: Exception, request: ToolCallRequest) -> str | None:
    """The error tool message's text for a handle's ``ToolException``; ``None`` lets any other exception propagate."""
    if isinstance(exc, ToolException):
        return str(exc)
    return None


def _tool_message_block(tool: str, block: ContentBlock) -> TextContentBlock | ImageContentBlock | FileContentBlock:
    """``block`` of ``tool``'s MCP content as the library's content block a tool message carries."""
    if isinstance(block, TextContent):
        return create_text_block(block.text)
    if isinstance(block, ImageContent):
        return create_image_block(base64=block.data, mime_type=block.mimeType)
    if isinstance(block, AudioContent):
        raise UncarriedMediaResultError(tool, "audio")
    if isinstance(block, ResourceLink):
        return create_text_block(json.dumps(to_jsonable_python(block), ensure_ascii=False))
    resource = block.resource
    if isinstance(resource, TextResourceContents):
        data = base64.b64encode(resource.text.encode()).decode()
    else:
        data = resource.blob
    return create_file_block(base64=data, mime_type=resource.mimeType)


async def _run_call(call: ToolCall, name: str, arguments: dict[str, Any]) -> Any:
    try:
        result = await call(name, arguments)
    except ClientToolError as exc:
        raise ToolException(str(exc)) from exc
    if holds_media_content(result):
        return [_tool_message_block(name, block) for block in result]
    return result


def platform_tool_handle(name: str, description: str, call: ToolCall) -> StructuredTool:
    """The handle of the platform tool ``name``: its call is ``call(name, <the model's arguments>)``."""

    async def _run(**arguments: Any) -> Any:
        return await _run_call(call, name, arguments)

    return StructuredTool(name=name, description=description, args_schema=_OPEN_ARGUMENTS, coroutine=_run)


def preset_tool_handle(preset: PresetSpec, call: ToolCall) -> StructuredTool:
    """The handle of ``preset``: its call runs the base tool with the fixed kwargs under the model's arguments.

    A fixed key the model also gives keeps its fixed value.
    """

    async def _run(**arguments: Any) -> Any:
        supplied = {key: value for key, value in arguments.items() if key not in preset.fixed_kwargs}
        return await _run_call(call, preset.base_tool, {**preset.fixed_kwargs, **supplied})

    return StructuredTool(name=preset.name, description=preset.description, args_schema=_OPEN_ARGUMENTS, coroutine=_run)


def preset_arguments_schema(preset: PresetSpec, base_schema: dict[str, Any]) -> dict[str, Any]:
    """The arguments ``preset`` takes: its base tool's ``base_schema`` less the fixed kwargs.

    A ``required`` that is not a list of names raises ``TypeError``.
    """
    base_required = base_schema.get("required", [])
    if not isinstance(base_required, list) or not all(isinstance(name, str) for name in base_required):
        raise TypeError(
            f"preset base tool {preset.base_tool!r} declares a malformed input schema 'required': "
            f"expected a list of property names, got {base_required!r}"
        )
    properties = {
        key: value for key, value in base_schema.get("properties", {}).items() if key not in preset.fixed_kwargs
    }
    required = [name for name in base_required if name in properties]
    return {"type": "object", "properties": properties, "required": required}
