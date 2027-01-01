"""A Redis reply, or a key's stored value, read as text from a client that decodes its replies and one that does not."""

from __future__ import annotations

from typing import cast

import pytest
from redis.asyncio import Redis

from tai42_kit.clients.redis_text import redis_key_text, redis_text


@pytest.mark.parametrize("reply", ["é-1", "é-1".encode(), bytearray("é-1".encode())])
def test_a_reply_is_text_whichever_way_its_client_decodes(reply: bytes | bytearray | str) -> None:
    assert redis_text(reply) == "é-1"


def test_bytes_that_are_no_utf8_raise() -> None:
    with pytest.raises(UnicodeDecodeError):
        redis_text(b"\xff")


class _OneKeyRedis:
    """A client whose Redis holds ``reply`` under ``held`` and nothing else."""

    def __init__(self, reply: bytes | str) -> None:
        self._reply = reply

    async def get(self, key: str) -> bytes | str | None:
        return self._reply if key == "held" else None


@pytest.mark.parametrize("reply", ["é-1", "é-1".encode(), "", b""])
async def test_a_keys_text_is_read_whichever_way_its_client_decodes(reply: bytes | str) -> None:
    client = cast("Redis", _OneKeyRedis(reply))
    assert await redis_key_text(client, "held") == redis_text(reply)


async def test_an_absent_key_has_no_text() -> None:
    client = cast("Redis", _OneKeyRedis("é-1"))
    assert await redis_key_text(client, "absent") is None
