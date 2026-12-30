"""Pure extraction of an MCP tool response into a plain Python value.

Generic helpers usable by any plugin: detect a tool error, read a failed run's error result back, pull the error text,
and reduce a tool response (structured content, a text/JSON content list, or the
content blocks beside them) to a deterministic value for programmatic (no-agent) use. No monitoring or framework
coupling — callers that want to annotate a span on error do so at the call site.
"""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from mcp.types import CallToolResult


def _safe_get(obj: Any, camel_key: str, snake_key: str | None = None, default: Any = None) -> Any:
    if snake_key is None:
        snake_key = re.sub(r"(?<!^)(?=[A-Z])", "_", camel_key).lower()
    if isinstance(obj, dict):
        return obj.get(camel_key, obj.get(snake_key, default))
    return getattr(obj, camel_key, getattr(obj, snake_key, default))


def tool_has_error(response: Any) -> bool:
    """Whether an MCP tool response is flagged as an error (``isError``/``is_error``)."""
    return bool(_safe_get(response, "isError", "is_error", default=False))


def failed_result(value: Any) -> CallToolResult | None:
    """The error result ``value``, what a run of a tool answered, holds; ``None`` where the tool did not fail.

    A run answers a failed call as the JSON of its whole MCP result, which its ``content`` tells from a tool's own
    data. The result is handed on as its type, by which a caller reads it as a failure.
    """
    if not isinstance(value, dict) or not isinstance(value.get("content"), list) or not tool_has_error(value):
        return None
    # Imported at the call, so the module itself loads no MCP stack.
    from mcp.types import CallToolResult

    return CallToolResult.model_validate(value)


def extract_tool_error(response: Any) -> str:
    """Pull the human-readable error text from an MCP tool response.

    Reads the first content item (dict ``text`` key, an object ``.text``
    attribute, or a plain string), falling back to ``"Unknown error"`` when no
    text is present.
    """
    content = _safe_get(response, "content", default=[])
    error_text = "Unknown error"
    if content and isinstance(content, list) and len(content) > 0:
        first_item = content[0]
        if isinstance(first_item, dict):
            error_text = first_item.get("text", error_text)
        elif hasattr(first_item, "text"):
            error_text = first_item.text or error_text
        elif isinstance(first_item, str):
            error_text = first_item
    return str(error_text)


def _is_kept_block(item: Any) -> bool:
    """Whether a content item is an MCP content block other than text, kept as itself."""
    # Imported at the call, so the module itself loads no MCP stack.
    from mcp.types import ContentBlock, TextContent

    return isinstance(item, ContentBlock) and not isinstance(item, TextContent)


def _reduced_item(item: Any) -> Any:
    """A content item reduced: a block other than text kept as itself, anything else its text, parsed where JSON.

    A text Python does not read as JSON, one of too many digits or levels included, is given as it came.
    """
    if _is_kept_block(item):
        return item
    text_val = item.text if getattr(item, "type", None) == "text" and hasattr(item, "text") else item
    text = str(text_val)
    try:
        return json.loads(text.strip())
    except (ValueError, RecursionError):
        return text


def extract_tool_output(response: Any) -> Any:
    """Reduce an MCP tool response to the value a programmatic (no-agent) caller reads.

    An error response is returned unchanged. A response with structured content gives that
    structured content where its content holds no MCP content block other than text, else the
    response whole as a ``ToolResult`` of its content and structured content, so a media block it
    holds is kept beside the structured value. A response with none gives its content: each MCP content block other
    than text kept as itself, every other item its text, parsed where it is JSON; one item alone is
    that item.
    """
    if tool_has_error(response):
        return response

    structured = _safe_get(response, "structuredContent", "structured_content")
    content = _safe_get(response, "content", default=None)
    if structured is not None:
        if isinstance(content, (list, tuple)) and any(_is_kept_block(item) for item in content):
            from fastmcp.tools.base import ToolResult

            return ToolResult(content=list(content), structured_content=structured)
        return structured

    if not content or isinstance(content, str):
        return content

    if isinstance(content, (list, tuple)):
        reduced = [_reduced_item(item) for item in content]
        if len(reduced) == 1:
            return reduced[0]
        return reduced

    return content
