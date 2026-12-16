"""The media union a tool returns: an image, an audio or a file.

Each member is a fastmcp type that serializes itself to MCP content
(``to_image_content`` / ``to_audio_content`` / ``to_resource_content``).
"""

from __future__ import annotations

from fastmcp.utilities.types import Audio, File, Image

MediaBlock = Image | Audio | File

__all__ = ["MediaBlock"]
