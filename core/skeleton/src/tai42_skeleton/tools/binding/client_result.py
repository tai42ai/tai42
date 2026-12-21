"""What a client-tool handle hands its engine of one run of a tool.

A result that holds a media block and is no error is handed as its MCP content, whether the handle's
tool is a function or a preset; any other result as the value ``run_tool`` makes of it. A secret is
masked in either.
"""

from __future__ import annotations

from typing import Any

from fastmcp.tools.base import Tool, ToolResult
from mcp.types import ContentBlock
from tai42_contract.interactions import RunEnd
from tai42_contract.secrets import mask_secrets
from tai42_kit.media import MediaBlock, MediaContent, holds_media_content

from tai42_skeleton.tools.binding.in_process_run import output_mapped
from tai42_skeleton.tools.binding.preset_tool import base_tool_of
from tai42_skeleton.tools.run_value import content_form


def _is_media(value: Any) -> bool:
    """Whether ``value`` is a media block the tool's conversion makes a content block of."""
    return isinstance(value, MediaBlock | MediaContent)


def _media_content(result: ToolResult) -> list[ContentBlock] | None:
    """``result``'s MCP content where it holds a media block and ``result`` is no error, else ``None``."""
    if not result.is_error and holds_media_content(result.content):
        return result.content
    return None


def _is_media_return(returned: Any) -> bool:
    """Whether ``returned`` is a media block, alone or as an item of a list or tuple."""
    return _is_media(returned) or (isinstance(returned, (list, tuple)) and any(_is_media(item) for item in returned))


def _returned_content(tool: Tool, returned: Any, value: Any) -> list[ContentBlock] | None:
    """The MCP content of ``returned``, the return of ``tool``'s body, where it holds a media and is no error.

    Made by the conversion of the function at the bottom of ``tool``. ``None`` where a preset's output map made the
    answer a value of its own. A run's end is the result it holds.
    """
    if output_mapped(tool, returned):
        return None
    if isinstance(returned, RunEnd):
        return _returned_content(tool, returned.result, value.result)
    tool = base_tool_of(tool)
    if isinstance(returned, ToolResult):
        return _media_content(tool.convert_result(returned))
    if not _is_media_return(returned):
        return None
    return tool.convert_result(content_form(returned, mask_secrets(value))).content


def handed_result(tool: Tool, returned: Any, value: Any) -> Any:
    """What the handle hands of a run of ``tool`` whose body returned ``returned``, a park signal excepted.

    A media return (a media block, alone or as an item of a list or tuple) is handed as the content the
    function's conversion makes of it, masked; a returned ``ToolResult`` as its content where that holds a media and
    it is no error. Any other return is handed as ``value``, the run's value, masked, a media inside it as its JSON.
    """
    content = _returned_content(tool, returned, value)
    return mask_secrets(value) if content is None else content


__all__ = ["handed_result"]
