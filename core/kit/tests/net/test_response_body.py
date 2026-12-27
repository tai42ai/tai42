"""The bounded response-body reader: what it unpacks, the size of its pieces, and what it refuses."""

from __future__ import annotations

import gzip
import zlib
from collections.abc import AsyncIterator

import httpx
import pytest

from tai42_kit.net.response_body import PIECE_BYTES, iter_response_body

_TEXT = b"the quick brown fox " * 20_000


class _Chunks(httpx.AsyncByteStream):
    """A body arriving in chunks of ``size`` bytes."""

    def __init__(self, body: bytes, size: int) -> None:
        self._body = body
        self._size = size
        self.sent = 0

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for start in range(0, len(self._body), self._size):
            self.sent += 1
            yield self._body[start : start + self._size]


def _response(body: bytes, encoding: str | None, size: int = 65536) -> httpx.Response:
    headers = {} if encoding is None else {"Content-Encoding": encoding}
    return httpx.Response(
        200, headers=headers, stream=_Chunks(body, size), request=httpx.Request("GET", "https://h.example/x")
    )


def _raw_deflate(body: bytes) -> bytes:
    packer = zlib.compressobj(wbits=-zlib.MAX_WBITS)
    return packer.compress(body) + packer.flush()


@pytest.mark.parametrize("size", [1, 7, 65536])
@pytest.mark.parametrize(
    ("encoding", "body"),
    [
        (None, _TEXT),
        ("identity", _TEXT),
        ("gzip", gzip.compress(_TEXT)),
        ("GZIP", gzip.compress(_TEXT)),
        ("deflate", zlib.compress(_TEXT)),
        ("deflate", _raw_deflate(_TEXT)),
        ("deflate, gzip", gzip.compress(zlib.compress(_TEXT))),
        ("x-unregistered", _TEXT),
    ],
    ids=["none", "identity", "gzip", "upper-case", "deflate", "deflate-no-header", "stacked", "unregistered"],
)
async def test_a_body_is_unpacked_to_the_bytes_its_sender_packed(encoding: str | None, body: bytes, size: int) -> None:
    if size == 1 and len(body) == len(_TEXT):
        size = 1000
    pieces = [piece async for piece in iter_response_body(_response(body, encoding, size))]
    assert b"".join(pieces) == _TEXT
    assert max(map(len, pieces)) <= PIECE_BYTES


@pytest.mark.parametrize("layers", [1, 2, 3])
async def test_a_small_body_that_unpacks_to_a_large_one_comes_in_bounded_pieces(layers: int) -> None:
    body = bytes(8 * 1024 * 1024)
    for _ in range(layers):
        body = gzip.compress(body)
    sizes = [len(p) async for p in iter_response_body(_response(body, ", ".join(["gzip"] * layers)))]
    assert sum(sizes) == 8 * 1024 * 1024
    assert max(sizes) <= PIECE_BYTES


@pytest.mark.parametrize("encoding", ["br", "zstd", "gzip, br"])
async def test_an_encoding_that_was_not_asked_for_is_refused(encoding: str) -> None:
    with pytest.raises(httpx.DecodingError, match="the server answered in an encoding that was not asked for"):
        [piece async for piece in iter_response_body(_response(b"packed", encoding))]


@pytest.mark.parametrize("encoding", ["gzip", "deflate"])
async def test_a_body_that_is_not_in_its_encoding_is_a_decoding_error(encoding: str) -> None:
    with pytest.raises(httpx.DecodingError):
        [piece async for piece in iter_response_body(_response(b"\xff\xff plain text", encoding))]


async def test_what_follows_the_end_of_a_packed_body_is_left_out() -> None:
    body = gzip.compress(b"whole") + b"trailing" * 1000
    assert b"".join([p async for p in iter_response_body(_response(body, "gzip", 16))]) == b"whole"


async def test_a_response_its_transport_already_read_gives_its_content() -> None:
    response = httpx.Response(200, content=gzip.compress(_TEXT), headers={"Content-Encoding": "gzip"})
    assert b"".join([piece async for piece in iter_response_body(response)]) == _TEXT


async def test_a_reader_left_early_pulls_no_further_chunk() -> None:
    stream = _Chunks(_TEXT, 1000)
    response = httpx.Response(200, stream=stream)
    async for _piece in iter_response_body(response):
        break
    assert stream.sent == 1
