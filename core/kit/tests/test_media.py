"""The media union: an image, an audio and a file are media blocks; nothing else is."""

from __future__ import annotations

import pytest
from fastmcp.utilities.types import Audio, File, Image

from tai42_kit.media import MediaBlock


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
