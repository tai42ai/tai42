"""A Redis reply read as text, from a client that decodes its replies and from one that does not."""

from __future__ import annotations

import pytest

from tai42_kit.clients.redis_text import redis_text


@pytest.mark.parametrize("reply", ["é-1", "é-1".encode(), bytearray("é-1".encode())])
def test_a_reply_is_text_whichever_way_its_client_decodes(reply: bytes | bytearray | str) -> None:
    assert redis_text(reply) == "é-1"


def test_bytes_that_are_no_utf8_raise() -> None:
    with pytest.raises(UnicodeDecodeError):
        redis_text(b"\xff")
