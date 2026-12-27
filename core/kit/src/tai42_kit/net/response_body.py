"""The one reader of a remote server's response body, unpacked in pieces of a bounded size.

httpx unpacks each chunk it receives whole, and a few kilobytes of a compressed body can hold hundreds
of megabytes. :func:`iter_response_body` never holds more than :data:`PIECE_BYTES` of unpacked body per
encoding, so a caller that stops at its own size limit takes no more memory than that limit and one piece.
"""

from __future__ import annotations

import zlib
from collections.abc import AsyncGenerator, Iterator, Sequence
from contextlib import aclosing
from typing import Final, cast

import httpx

#: The most bytes of an unpacked body one piece holds.
PIECE_BYTES: Final = 64 * 1024

#: The ``Accept-Encoding`` of a request whose answer :func:`iter_response_body` reads: the encodings it unpacks.
ACCEPT_ENCODING: Final = "gzip, deflate"

# The encodings httpx would unpack whole where their optional packages are installed. A server that
# sends one was not asked for it.
_UNBOUNDED_ENCODINGS: Final = frozenset({"br", "zstd"})


class _Unpacker:
    """One ``gzip`` or ``deflate`` layer of a body."""

    def __init__(self, encoding: str) -> None:
        self._stream = zlib.decompressobj(zlib.MAX_WBITS | 16 if encoding == "gzip" else zlib.MAX_WBITS)
        # A server may send "deflate" without its zlib header; the first two bytes tell.
        self._may_lack_header = encoding == "deflate"
        self._head = b""

    def pieces(self, data: bytes) -> Iterator[bytes]:
        while not self._stream.eof:
            piece = self._unpack(data)
            if piece:
                yield piece
            data = self._stream.unconsumed_tail
            # A full piece may leave unpacked bytes inside the stream with no input left over.
            if not data and len(piece) < PIECE_BYTES:
                return

    def _unpack(self, data: bytes) -> bytes:
        if self._may_lack_header:
            data = self._head + data
            if len(data) < 2:
                self._head = data
                return b""
            self._may_lack_header = False
            try:
                return self._stream.decompress(data, PIECE_BYTES)
            except zlib.error:
                self._stream = zlib.decompressobj(-zlib.MAX_WBITS)
        return self._stream.decompress(data, PIECE_BYTES)


def _unpackers(response: httpx.Response) -> list[_Unpacker]:
    """The body's packed layers, outermost first; an encoding httpx does not know is left as it came."""
    encodings = [name.strip().lower() for name in response.headers.get("Content-Encoding", "").split(",")]
    if not _UNBOUNDED_ENCODINGS.isdisjoint(encodings):
        raise httpx.DecodingError(
            f"the server answered in an encoding that was not asked for: {', '.join(encodings)}",
            request=response.request,
        )
    return [_Unpacker(name) for name in reversed(encodings) if name in ("gzip", "deflate")]


def _unpacked(data: bytes, layers: Sequence[_Unpacker]) -> Iterator[bytes]:
    if not layers:
        yield data
        return
    for piece in layers[0].pieces(data):
        yield from _unpacked(piece, layers[1:])


async def iter_response_body(response: httpx.Response) -> AsyncGenerator[bytes]:
    """Yield the body of a streamed ``response`` unpacked, a compressed one in pieces of at most ``PIECE_BYTES``.

    Send the request with ``Accept-Encoding`` :data:`ACCEPT_ENCODING`: a body in ``br`` or ``zstd``, and
    one that is not in the encoding it names, raises ``httpx.DecodingError``.
    """
    if response.is_stream_consumed:
        # The transport handed over a response it had already read, unpacked by httpx.
        yield response.content
        return
    layers = _unpackers(response)
    # httpx builds ``aiter_raw`` as an async generator, typed as a plain iterator.
    async with aclosing(cast("AsyncGenerator[bytes]", response.aiter_raw())) as chunks:
        async for chunk in chunks:
            try:
                for piece in _unpacked(chunk, layers):
                    yield piece
            except zlib.error as exc:
                raise httpx.DecodingError(str(exc), request=response.request) from exc


__all__ = ["ACCEPT_ENCODING", "PIECE_BYTES", "iter_response_body"]
