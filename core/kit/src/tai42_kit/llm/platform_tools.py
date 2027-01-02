"""The adapter that binds platform tools, and presets over them, to a model loop by name.

A handle is a ``StructuredTool`` of the tool's name that declares the arguments of the schema it is
given and checks none: the call its caller gives, ``call(name, arguments)``, validates them. The
handle returns the call's result.
A result that is MCP content holding a media block (:func:`~tai42_kit.media.holds_media_content`)
is carried block by block, in its order, each block by what it holds: a text as the library's
text block; an image's bytes, an ``ImageContent``'s or an embedded ``image/*`` blob's, as its
image block; any other embedded blob as its file block, ``application/octet-stream`` where it
names no mime; each such image or file led by a text block of its content block's JSON without
its bytes where that block has a field beside its bytes, mime and type that is not null; a
resource link, an embedded text resource and an embedded ``text/*`` blob as a text block of
their JSON, every field with its nulls. A tool message keeps no audio and no plaintext block,
so content holding an ``AudioContent`` or an embedded ``audio/*`` blob raises
:class:`UncarriedMediaResultError`. A list that is no such content and holds anything but texts
is plain data, its JSON text (:func:`plain_result_content`). A call that returns a
:class:`~tai42_contract.interactions.SuspendedInteraction` answers with its pause marker, and the
tool message's ``artifact``, which no tool's data reaches, holds that marker too: a pause is read
there alone (:func:`message_pause`). A call that raises
:class:`~tai42_contract.tools.ClientToolError` raises a ``ToolException`` with the error's text,
which :func:`on_error` hands the library's ``ToolErrorMiddleware`` as an error tool message; every
other exception leaves the handle as it is. While a handle runs, :func:`current_tool_call_id` is
the model's own id of the call it answers.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Iterable
from contextvars import ContextVar
from typing import Any, Literal, override

from langchain.agents.middleware import ToolCallRequest
from langchain_core.messages import ToolMessage
from langchain_core.messages.content import (
    FileContentBlock,
    ImageContentBlock,
    TextContentBlock,
    create_file_block,
    create_image_block,
    create_text_block,
)
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import StructuredTool, ToolException
from mcp.types import AudioContent, BlobResourceContents, ContentBlock, EmbeddedResource, ImageContent, TextContent
from pydantic_core import to_jsonable_python
from tai42_contract.interactions import SuspendedInteraction
from tai42_contract.presets import PresetSpec
from tai42_contract.tools import ClientToolError

from tai42_kit.interactions.park_marker import read_suspended_interaction_marker, suspended_interaction_marker
from tai42_kit.media import holds_media_content
from tai42_kit.utils.lc.open_arguments_tool import OpenArgumentsTool

__all__ = [
    "DuplicateToolNameError",
    "ToolCall",
    "UncarriedMediaResultError",
    "check_unique_tool_names",
    "current_tool_call_id",
    "message_pause",
    "on_error",
    "plain_result_content",
    "platform_tool_handle",
    "preset_arguments_schema",
    "preset_tool_handle",
]

#: The call a handle runs: the tool's name and the model's arguments, answered with the tool's result.
ToolCall = Callable[[str, dict[str, Any]], Awaitable[Any]]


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
        super().__init__(f"tool {tool} answered {kind}, which the model call does not pass to the model")


_UNLABELLED_BYTES = "application/octet-stream"

_ToolMessageBlock = TextContentBlock | ImageContentBlock | FileContentBlock


def check_unique_tool_names(names: Iterable[str]) -> None:
    """Raise :class:`DuplicateToolNameError` for the first name of ``names`` that an earlier one already holds."""
    seen: set[str] = set()
    for name in names:
        if name in seen:
            raise DuplicateToolNameError(name)
        seen.add(name)


def on_error(exc: Exception, request: ToolCallRequest) -> str | None:  # noqa: ARG001 - the error middleware hands the call beside its error; the text is the error's alone
    """The error tool message's text for a handle's ``ToolException``; ``None`` lets any other exception propagate."""
    if isinstance(exc, ToolException):
        return str(exc)
    return None


def _json_text_block(block: dict[str, Any]) -> TextContentBlock:
    return create_text_block(json.dumps(block, ensure_ascii=False))


def _mime_kind(mime: str | None) -> str | None:
    return None if mime is None else mime.partition("/")[0].lower()


def _carried_bytes(described: dict[str, Any], media: ImageContentBlock | FileContentBlock) -> list[_ToolMessageBlock]:
    """``media`` led by ``described``, its content block's JSON less its bytes, where that names more than its kind."""
    if any(value is not None for key, value in described.items() if key not in ("type", "mimeType")):
        return [_json_text_block(described), media]
    return [media]


def _tool_message_blocks(tool: str, block: ContentBlock) -> list[_ToolMessageBlock]:
    """``block`` of ``tool``'s MCP content as the library's content blocks a tool message carries."""
    if isinstance(block, TextContent):
        return [create_text_block(block.text)]
    if isinstance(block, AudioContent):
        raise UncarriedMediaResultError(tool, "audio")
    as_json: dict[str, Any] = to_jsonable_python(block)
    if isinstance(block, ImageContent):
        del as_json["data"]
        return _carried_bytes(as_json, create_image_block(base64=block.data, mime_type=block.mimeType))
    if not isinstance(block, EmbeddedResource) or not isinstance(block.resource, BlobResourceContents):
        return [_json_text_block(as_json)]
    resource = block.resource
    kind = _mime_kind(resource.mimeType)
    if kind == "text":
        return [_json_text_block(as_json)]
    if kind == "audio":
        raise UncarriedMediaResultError(tool, "audio")
    del as_json["resource"]["blob"]
    if kind == "image":
        return _carried_bytes(as_json, create_image_block(base64=resource.blob, mime_type=resource.mimeType))
    mime = resource.mimeType or _UNLABELLED_BYTES
    return _carried_bytes(as_json, create_file_block(base64=resource.blob, mime_type=mime))


def plain_result_content(value: Any) -> Any:
    """``value``, a tool's plain data, as a tool message is given it: a list holding more than texts as its JSON text.

    The library takes a list of mappings for message content by their ``type`` alone; the ``str`` of a
    list no JSON encoder renders stands in its JSON's place. Every other value is returned as it is.
    """
    if not isinstance(value, list) or all(isinstance(item, str) for item in value):
        return value
    try:
        return json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError, RecursionError):
        return str(value)


def message_pause(message: ToolMessage) -> dict[str, Any] | None:
    """The marker's payload of the pause a handle answered ``message`` with, or ``None`` where it is no pause.

    A tool's data of a marker's shape is no pause.
    """
    return read_suspended_interaction_marker(message.artifact)


async def _run_call(call: ToolCall, name: str, arguments: dict[str, Any]) -> tuple[Any, dict[str, Any] | None]:
    """The content and the artifact of the tool message the call is answered with; only a pause has an artifact."""
    try:
        result = await call(name, arguments)
    except ClientToolError as exc:
        raise ToolException(str(exc)) from exc
    if isinstance(result, SuspendedInteraction):
        marker = suspended_interaction_marker(
            result.interaction_id,
            result.expiry_at,
            result.resume_owner,
            interaction_ids=result.interaction_ids,
            caller_interaction_ids=result.caller_interaction_ids,
        )
        return marker, marker
    if holds_media_content(result):
        return [carried for block in result for carried in _tool_message_blocks(name, block)], None
    return plain_result_content(result), None


_tool_call_id: ContextVar[str | None] = ContextVar("tai42_model_tool_call_id", default=None)


def current_tool_call_id() -> str | None:
    """The model's own id of the tool call the running handle answers; ``None`` outside one or where it has none."""
    return _tool_call_id.get()


class _PlatformTool(OpenArgumentsTool):
    """A tool that keeps the id of the model's call for what the handle runs."""

    response_format: Literal["content", "content_and_artifact"] = "content_and_artifact"

    @override
    async def ainvoke(self, input: Any, config: RunnableConfig | None = None, **kwargs: Any) -> Any:
        """Run the handle on ``input``, the model's tool call or its arguments alone."""
        is_tool_call = isinstance(input, dict) and input.get("type") == "tool_call"
        token = _tool_call_id.set(input.get("id") if is_tool_call else None)
        try:
            return await super().ainvoke(input, config, **kwargs)
        finally:
            _tool_call_id.reset(token)


def platform_tool_handle(name: str, description: str, call: ToolCall, input_schema: dict[str, Any]) -> StructuredTool:
    """The handle of the platform tool ``name``, which takes the arguments of ``input_schema``.

    Its call is ``call(name, <the model's arguments>)``.
    """

    async def _run(**arguments: Any) -> tuple[Any, dict[str, Any] | None]:
        return await _run_call(call, name, arguments)

    return _PlatformTool(name=name, description=description, args_schema=input_schema, coroutine=_run)


def preset_tool_handle(preset: PresetSpec, call: ToolCall, input_schema: dict[str, Any]) -> StructuredTool:
    """The handle of ``preset``, which takes the arguments of ``input_schema``.

    Its call runs the base tool with the fixed kwargs under the model's arguments. A fixed key the
    model also gives keeps its fixed value.
    """

    async def _run(**arguments: Any) -> tuple[Any, dict[str, Any] | None]:
        supplied = {key: value for key, value in arguments.items() if key not in preset.fixed_kwargs}
        return await _run_call(call, preset.base_tool, {**preset.fixed_kwargs, **supplied})

    return _PlatformTool(name=preset.name, description=preset.description, args_schema=input_schema, coroutine=_run)


def preset_arguments_schema(preset: PresetSpec, base_schema: dict[str, Any]) -> dict[str, Any]:
    """The arguments ``preset`` takes: its base tool's ``base_schema`` less the fixed kwargs, its definitions kept.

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
    definitions = {key: base_schema[key] for key in ("$defs", "definitions") if key in base_schema}
    return {"type": "object", **definitions, "properties": properties, "required": required}
