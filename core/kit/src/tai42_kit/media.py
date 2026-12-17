"""The media a tool returns and the MCP content made of it.

:data:`MediaBlock` is the media union a tool returns: an image, an audio or a file, each a fastmcp
type that serializes itself to MCP content (``to_image_content`` / ``to_audio_content`` /
``to_resource_content``). :data:`MediaContent` is the MCP content block each becomes, and
:func:`holds_media_content` the one reading of whether a tool's MCP content holds one.
"""

from __future__ import annotations

from typing import TypeGuard

from fastmcp.utilities.types import Audio, File, Image
from mcp.types import AudioContent, ContentBlock, EmbeddedResource, ImageContent

MediaBlock = Image | Audio | File

MediaContent = ImageContent | AudioContent | EmbeddedResource


def holds_media_content(content: object) -> TypeGuard[list[ContentBlock]]:
    """Whether ``content`` is MCP content, a list of MCP content blocks, holding a :data:`MediaContent` block."""
    return (
        isinstance(content, list)
        and all(isinstance(block, ContentBlock) for block in content)
        and any(isinstance(block, MediaContent) for block in content)
    )


__all__ = ["MediaBlock", "MediaContent", "holds_media_content"]
