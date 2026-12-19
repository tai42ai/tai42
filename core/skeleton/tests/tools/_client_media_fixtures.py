"""A test-only tool returning one media case by name, for the client-tool handle's media tests.

``media_probe`` returns ``CASES[case]()``: a media block alone or in a list, MCP content blocks, a
returned ``ToolResult`` and values a media is nested in. Its return is unannotated, so FastMCP
derives no output schema for it.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from fastmcp.tools.base import ToolResult
from fastmcp.utilities.types import Audio, File, Image
from mcp.types import (
    AudioContent,
    EmbeddedResource,
    ImageContent,
    ResourceLink,
    TextContent,
    TextResourceContents,
)
from pydantic import AnyUrl, BaseModel
from tai42_contract.app import tai42_app
from tai42_contract.secrets import SecretValue

IMAGE_BYTES = b"image-bytes"
AUDIO_BYTES = b"audio-bytes"
FILE_BYTES = b"%PDF-file-bytes"


def image() -> Image:
    return Image(data=IMAGE_BYTES, format="png")


def image_block() -> ImageContent:
    return image().to_image_content()


def audio_block() -> AudioContent:
    return Audio(data=AUDIO_BYTES, format="wav").to_audio_content()


def text_block(text: str) -> TextContent:
    return TextContent(type="text", text=text)


def link_block() -> ResourceLink:
    return ResourceLink(type="resource_link", uri=AnyUrl("file:///notes.txt"), name="notes")


def text_resource_block() -> EmbeddedResource:
    resource = TextResourceContents(uri=AnyUrl("file:///note.txt"), mimeType="text/plain", text="a note")
    return EmbeddedResource(type="resource", resource=resource)


class Shot(BaseModel):
    """A model holding an image content block."""

    shot: ImageContent


@dataclass
class ShotRecord:
    """A dataclass holding an image content block."""

    shot: ImageContent


class Reading(BaseModel):
    """A plain model return."""

    level: int
    note: str | None = None


@dataclass
class ReadingRecord:
    """A plain dataclass return."""

    level: int
    note: str | None = None


STRUCTURED = {"count": 2}
WRAPPED_META = {"fastmcp": {"wrap_result": True}}

CASES: dict[str, Callable[[], Any]] = {
    "image": image,
    "audio": lambda: Audio(data=AUDIO_BYTES, format="wav"),
    "file": lambda: File(data=FILE_BYTES, format="pdf"),
    "image_list": lambda: [image()],
    "audio_list": lambda: [Audio(data=AUDIO_BYTES, format="wav")],
    "file_list": lambda: [File(data=FILE_BYTES, format="pdf")],
    "image_beside_text": lambda: [image(), "a caption"],
    "text_beside_image": lambda: ["hello", image()],
    "image_tuple": lambda: (image(), "a caption"),
    "two_images": lambda: [image(), image()],
    "own_blocks": lambda: [text_block("own text"), image_block()],
    "image_beside_link": lambda: [image(), link_block()],
    "text_beside_link": lambda: ["see the notes", link_block()],
    "secret_beside_image": lambda: [image(), {"token": SecretValue("tok-4242-xyzzy")}],
    "result_image": lambda: ToolResult(content=[image_block()]),
    "result_audio": lambda: ToolResult(content=[audio_block()]),
    "result_image_two_texts": lambda: ToolResult(content=[text_block("one"), image_block(), text_block("two")]),
    "structured_image": lambda: ToolResult(content=[image_block()], structured_content=STRUCTURED),
    "structured_image_other_text": lambda: ToolResult(
        content=[text_block("not its value"), image_block()], structured_content=STRUCTURED
    ),
    "structured_image_its_text": lambda: ToolResult(
        content=[text_block('{"count": 2}'), image_block()], structured_content=STRUCTURED
    ),
    "wrapped_image_its_text": lambda: ToolResult(
        content=[text_block("[1, 2]"), image_block()], structured_content={"result": [1, 2]}, meta=WRAPPED_META
    ),
    "wrapped_image": lambda: ToolResult(
        content=[image_block()], structured_content={"result": "ok"}, meta=WRAPPED_META
    ),
    "structured_no_media": lambda: ToolResult(content=[text_block("a summary")], structured_content=STRUCTURED),
    "error_image": lambda: ToolResult(content=[text_block("failed"), image_block()], is_error=True),
    "error_audio": lambda: ToolResult(content=[text_block("failed"), audio_block()], is_error=True),
    "model": lambda: Reading(level=3),
    "dataclass": lambda: ReadingRecord(level=3),
    "link": link_block,
    "mapping_image": lambda: {"img": image()},
    "image_beside_mapping_image": lambda: [image(), {"img": image()}],
    "image_beside_list_image": lambda: [image(), [image()]],
    "mapping_audio_block": lambda: {"clip": audio_block()},
    "model_image_block": lambda: Shot(shot=image_block()),
    "dataclass_image_block": lambda: ShotRecord(shot=image_block()),
    "list_in_list_image_block": lambda: [[image_block()]],
    "mapping_text_resource": lambda: {"note": text_resource_block()},
    "image_beside_mapping_image_block": lambda: [image(), {"thumb": image_block()}],
    "mapping_link": lambda: {"link": link_block()},
    "mapping_secret_image_block": lambda: {"secret": SecretValue(image_block())},
}


@tai42_app.tools.tool
def media_probe(case: str):
    """Return the media case named ``case``."""
    return CASES[case]()
