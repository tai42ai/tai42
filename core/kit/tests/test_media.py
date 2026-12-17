"""The media union and the one reading of whether a tool's MCP content holds a media block."""

from __future__ import annotations

from typing import Any

import pytest
from fastmcp.utilities.types import Audio, File, Image
from mcp.types import ResourceLink, TextContent
from pydantic import AnyUrl

from tai42_kit.media import MediaBlock, MediaContent, holds_media_content


@pytest.mark.parametrize(
    "block",
    [
        Image(data=b"\x89PNG", format="png"),
        Audio(data=b"RIFF", format="wav"),
        File(data=b"%PDF", format="pdf"),
    ],
    ids=["image", "audio", "file"],
)
def test_each_fastmcp_media_form_is_a_media_block(block: object) -> None:
    assert isinstance(block, MediaBlock)


def test_text_is_not_a_media_block() -> None:
    assert not isinstance("plain text", MediaBlock)


_TEXT = TextContent(type="text", text="words")
_IMAGE = Image(data=b"\x89PNG", format="png").to_image_content()
_AUDIO = Audio(data=b"RIFF", format="wav").to_audio_content()
_RESOURCE = File(data=b"%PDF", format="pdf").to_resource_content()
_LINK = ResourceLink(type="resource_link", uri=AnyUrl("file:///a.txt"), name="a")


@pytest.mark.parametrize(
    ("block", "is_media"),
    [(_TEXT, False), (_IMAGE, True), (_AUDIO, True), (_RESOURCE, True), (_LINK, False)],
    ids=["text", "image", "audio", "embedded-resource", "resource-link"],
)
def test_the_reading_over_each_of_mcps_five_block_kinds(block: Any, is_media: bool) -> None:
    assert isinstance(block, MediaContent) is is_media
    assert holds_media_content([block]) is is_media


def test_content_holding_a_media_block_among_others_holds_media() -> None:
    assert holds_media_content([_TEXT, _LINK, _IMAGE])


def test_content_with_no_media_block_holds_none() -> None:
    assert not holds_media_content([_TEXT, _LINK])
    assert not holds_media_content([])


@pytest.mark.parametrize(
    "value",
    [_IMAGE, (_IMAGE,), [_IMAGE, "words"], [Image(data=b"\x89PNG", format="png")], {"content": [_IMAGE]}, "words"],
    ids=["a-lone-block", "a-tuple", "a-list-with-a-non-block", "a-media-not-content", "a-mapping", "text"],
)
def test_a_value_that_is_no_list_of_mcp_content_blocks_holds_no_media_content(value: object) -> None:
    assert not holds_media_content(value)
