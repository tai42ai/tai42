"""What of a tool's answer is the result of a conversion: its texts for plain text, its one file for another format."""

from __future__ import annotations

import base64
from collections.abc import Sequence
from typing import Any, Final

from mcp.types import ContentBlock, EmbeddedResource, TextContent, TextResourceContents
from pydantic import TypeAdapter, ValidationError
from tai42_kit.media import MediaContent

from tai42_skeleton.media_formats.formats import TEXT_FORMAT, format_label
from tai42_skeleton.tools.adapters.mcp_tool_to_func import SentAnswer
from tai42_skeleton.tools.run_value import ToolResultEncodingError, tool_run_value

_ANSWER_ITEMS: Final[TypeAdapter[list[str | ContentBlock]]] = TypeAdapter(list[str | ContentBlock])


class NoConversionResultError(Exception):
    """A tool's answer holds no result for the format asked for; the message says what it gave."""


def conversion_result(tool_name: str, value: Any, sent: SentAnswer, to_format: str) -> bytes:
    """The content, of the type ``to_format``, that ``tool_name``'s answer holds.

    ``value`` is the run's value and ``sent`` the holder the run's call brought. For plain text it is every text of
    the answer, joined by a line break, in UTF-8; an empty text is a result. For another format it is the one media
    block of exactly that type. Raises :class:`NoConversionResultError` where the answer holds neither.
    """
    items = _answer_items(tool_name, value, sent)
    if to_format == TEXT_FORMAT:
        texts = [text for item in items if (text := _text_of(item)) is not None]
        if not texts:
            raise NoConversionResultError(f"the tool {tool_name} gave no text")
        return "\n".join(texts).encode()
    files = [item for item in items if isinstance(item, MediaContent) and _type_of(item) == to_format]
    if not files:
        raise NoConversionResultError(f"the tool {tool_name} gave no file of the format {format_label(to_format)}")
    if len(files) > 1:
        raise NoConversionResultError(
            f"the tool {tool_name} gave {len(files)} files of the format {format_label(to_format)}, not one"
        )
    return _content_of(tool_name, files[0])


def _answer_items(tool_name: str, value: Any, sent: SentAnswer) -> Sequence[str | ContentBlock]:
    """The texts and blocks of the answer; none where it is data.

    The content as it was sent is the answer while ``value`` is still what the adapter returned for it; else ``value``
    is: one text or block, or a list of nothing but these, a block as its JSON.
    """
    if sent.content is not None and _is_value_returned(tool_name, value, sent.value):
        return sent.content
    try:
        return _ANSWER_ITEMS.validate_python(value if isinstance(value, list) else [value])
    except ValidationError:
        return []


def _is_value_returned(tool_name: str, value: Any, returned: Any) -> bool:
    """Whether the run's ``value`` is still the adapter's ``returned``, compared in the form of a run's value."""
    try:
        return _same_json(value, tool_run_value(tool_name, returned))
    except ToolResultEncodingError:
        # No run's value has that form, so this one was made of something else.
        return False


def _same_json(left: Any, right: Any) -> bool:
    """Whether two JSON values are the same in type too: ``1`` is neither ``true`` nor ``1.0``, and NaN is itself."""
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(_same_json(item, right[key]) for key, item in left.items())
    if isinstance(left, list):
        return len(left) == len(right) and all(map(_same_json, left, right))
    if isinstance(left, float):
        return repr(left) == repr(right)
    return left == right


def _text_of(item: str | ContentBlock) -> str | None:
    """The text ``item`` is, a resource that carries its content as text among them, else ``None``."""
    if isinstance(item, str):
        return item
    if isinstance(item, TextContent):
        return item.text
    if isinstance(item, EmbeddedResource) and isinstance(item.resource, TextResourceContents):
        return item.resource.text
    return None


def _type_of(block: MediaContent) -> str | None:
    return block.resource.mimeType if isinstance(block, EmbeddedResource) else block.mimeType


def _content_of(tool_name: str, block: MediaContent) -> bytes:
    if isinstance(block, EmbeddedResource):
        if isinstance(block.resource, TextResourceContents):
            return block.resource.text.encode()
        encoded = block.resource.blob
    else:
        encoded = block.data
    try:
        return base64.b64decode(encoded, validate=True)
    except ValueError as exc:
        raise NoConversionResultError(f"the tool {tool_name} gave a file that is not valid base64") from exc


__all__ = ["NoConversionResultError", "conversion_result"]
