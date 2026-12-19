"""A probe tool that answers media in each form a tool may return it, so a test reads what its caller made of it.

``e2e_media_result`` answers the form ``form`` names: a fastmcp media alone or in a list, MCP content blocks, a
returned ``ToolResult`` or an MCP result marked an error, a mapping holding a media, a pydantic model or a lone
resource link. Registers at import.
"""

from __future__ import annotations

from typing import Any, Literal

from fastmcp.tools.base import ToolResult
from mcp.types import CallToolResult
from tai42_contract.app import tai42_app

from tai42_e2e_fixtures.media_results import (
    CAPTION,
    FIRST_TEXT,
    SECOND_TEXT,
    STRUCTURED,
    Measurement,
    audio_content,
    fastmcp_audio,
    fastmcp_file,
    fastmcp_image,
    image_content,
    resource_link,
    text_content,
)

MediaResultForm = Literal[
    "image",
    "file",
    "audio",
    "image-list",
    "audio-list",
    "text-and-image",
    "mcp-content",
    "result-image",
    "result-audio",
    "error-image",
    "error-audio",
    "structured-and-image",
    "two-texts-and-image",
    "image-and-link",
    "image-and-mapped-image",
    "mapped-image",
    "mapped-audio-content",
    "image-and-mapped-image-content",
    "model",
    "link",
]


def _answer(form: MediaResultForm) -> Any:
    match form:
        case "image":
            return fastmcp_image()
        case "file":
            return fastmcp_file()
        case "audio":
            return fastmcp_audio()
        case "image-list":
            return [fastmcp_image()]
        case "audio-list":
            return [fastmcp_audio()]
        case "text-and-image":
            return [CAPTION, fastmcp_image()]
        case "mcp-content":
            return [text_content(CAPTION), image_content()]
        case "result-image":
            return ToolResult(content=[image_content()])
        case "result-audio":
            return ToolResult(content=[audio_content()])
        case "error-image":
            return CallToolResult(content=[image_content()], isError=True)
        case "error-audio":
            return CallToolResult(content=[audio_content()], isError=True)
        case "structured-and-image":
            return ToolResult(content=[image_content()], structured_content=STRUCTURED)
        case "two-texts-and-image":
            return ToolResult(content=[text_content(FIRST_TEXT), text_content(SECOND_TEXT), image_content()])
        case "image-and-link":
            return [fastmcp_image(), resource_link()]
        case "image-and-mapped-image":
            return [fastmcp_image(), {"img": fastmcp_image()}]
        case "mapped-image":
            return {"img": fastmcp_image()}
        case "mapped-audio-content":
            return {"clip": audio_content()}
        case "image-and-mapped-image-content":
            return [fastmcp_image(), {"thumb": image_content()}]
        case "model":
            return Measurement()
        case "link":
            return resource_link()


@tai42_app.tools.tool(tags={"e2e"})
def e2e_media_result(form: MediaResultForm) -> Any:
    """Answer media in the form ``form`` names."""
    return _answer(form)


__all__ = ["MediaResultForm", "e2e_media_result"]
