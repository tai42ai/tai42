"""The media a fixture tool answers, by form: the bytes, and each MCP content block or fastmcp media made of them.

One home for both answering sides — the platform tool ``e2e_media_result`` and the managed MCP server's ``media``
tool — and for the test reading what reached the model, so a test compares against the same bytes the tool sent.
"""

from __future__ import annotations

import base64

from fastmcp.utilities.types import Audio, File, Image
from mcp.types import (
    Annotations,
    AudioContent,
    BlobResourceContents,
    EmbeddedResource,
    ImageContent,
    ResourceLink,
    TextContent,
    TextResourceContents,
)
from pydantic import AnyUrl, BaseModel

#: A valid 1x1 PNG.
PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC"
)
#: A minimal PDF.
PDF_BYTES = b"%PDF-1.4\n1 0 obj<</Type/Catalog>>endobj\ntrailer<</Root 1 0 R>>\n%%EOF\n"
#: A RIFF/WAVE header with no samples.
WAV_BYTES = (
    b"RIFF$\x00\x00\x00WAVEfmt \x10\x00\x00\x00\x01\x00\x01\x00@\x1f\x00\x00\x80>\x00\x00\x02\x00\x10\x00"
    b"data\x00\x00\x00\x00"
)
#: The text of a ``text/plain`` blob.
PLAIN_TEXT = "plain words in a blob"

PNG_BASE64 = base64.b64encode(PNG_BYTES).decode()
PDF_BASE64 = base64.b64encode(PDF_BYTES).decode()
WAV_BASE64 = base64.b64encode(WAV_BYTES).decode()
PLAIN_BASE64 = base64.b64encode(PLAIN_TEXT.encode()).decode()

#: The data URL an image block of the PNG reaches the chat wire as.
PNG_DATA_URL = f"data:image/png;base64,{PNG_BASE64}"
#: The data URL a file block of the PDF reaches the chat wire as.
PDF_DATA_URL = f"data:application/pdf;base64,{PDF_BASE64}"

#: The caption text beside an image, and the two texts of a two-text result.
CAPTION = "a caption beside the image"
FIRST_TEXT, SECOND_TEXT = "the first text", "the second text"
#: The structured content a result carries beside its image.
STRUCTURED = {"count": 3, "label": "structured"}
#: The annotation an annotated image carries.
IMAGE_ANNOTATIONS = Annotations(audience=["user"], priority=0.5)
#: The uris of the link and of each embedded resource.
LINK_URI = "https://example.com/linked"
TEXT_RESOURCE_URI = "file:///notes.txt"
PDF_URI = "file:///report.pdf"
PNG_URI = "file:///pixel.png"
PLAIN_URI = "file:///plain.txt"
WAV_URI = "file:///clip.wav"


class Measurement(BaseModel):
    """A pydantic model a tool answers."""

    name: str = "width"
    value: float = 1.5


def image_content(annotations: Annotations | None = None) -> ImageContent:
    """The PNG as an MCP image block."""
    return ImageContent(type="image", data=PNG_BASE64, mimeType="image/png", annotations=annotations)


def audio_content() -> AudioContent:
    """The WAV as an MCP audio block."""
    return AudioContent(type="audio", data=WAV_BASE64, mimeType="audio/wav")


def resource_link() -> ResourceLink:
    """A resource link, its optional fields unset."""
    return ResourceLink(type="resource_link", uri=AnyUrl(LINK_URI), name="linked")


def text_resource() -> EmbeddedResource:
    """An embedded text resource."""
    contents = TextResourceContents(uri=AnyUrl(TEXT_RESOURCE_URI), mimeType="text/plain", text=PLAIN_TEXT)
    return EmbeddedResource(type="resource", resource=contents)


def blob_resource(uri: str, mime: str, blob: str) -> EmbeddedResource:
    """An embedded blob resource."""
    return EmbeddedResource(type="resource", resource=BlobResourceContents(uri=AnyUrl(uri), mimeType=mime, blob=blob))


def text_content(text: str) -> TextContent:
    """An MCP text block."""
    return TextContent(type="text", text=text)


def fastmcp_image() -> Image:
    """The PNG as a fastmcp image."""
    return Image(data=PNG_BYTES, format="png")


def fastmcp_audio() -> Audio:
    """The WAV as a fastmcp audio."""
    return Audio(data=WAV_BYTES, format="wav")


def fastmcp_file() -> File:
    """The PDF as a fastmcp file named ``report``."""
    return File(data=PDF_BYTES, format="pdf", name="report")


__all__ = [
    "CAPTION",
    "FIRST_TEXT",
    "IMAGE_ANNOTATIONS",
    "LINK_URI",
    "PDF_BASE64",
    "PDF_BYTES",
    "PDF_DATA_URL",
    "PDF_URI",
    "PLAIN_BASE64",
    "PLAIN_TEXT",
    "PLAIN_URI",
    "PNG_BASE64",
    "PNG_BYTES",
    "PNG_DATA_URL",
    "PNG_URI",
    "SECOND_TEXT",
    "STRUCTURED",
    "TEXT_RESOURCE_URI",
    "WAV_BASE64",
    "WAV_BYTES",
    "WAV_URI",
    "Measurement",
    "audio_content",
    "blob_resource",
    "fastmcp_audio",
    "fastmcp_file",
    "fastmcp_image",
    "image_content",
    "resource_link",
    "text_content",
    "text_resource",
]
