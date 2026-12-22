"""Keyset paging: the opaque page cursor and a page cut past a cursor from rows already in order.

A cursor is a page's last sort key, its parts NUL-joined and the bytes encoded as unpadded
base64url, so the token survives a query string and a command-line argument alike (neither
carries a NUL byte).
"""

from __future__ import annotations

import base64
from collections.abc import Callable, Sequence

from tai42_contract.errors import ErrorKind

_SEPARATOR = "\x00"


class MalformedCursorError(ValueError):
    """A cursor that is no token :func:`pack_cursor` made for the listing that reads it."""

    __tai_error_kind__ = ErrorKind.BAD_INPUT

    def __init__(self) -> None:
        """The one refusal every paged listing answers a malformed cursor with."""
        super().__init__("'cursor' is malformed; use only a next_cursor a prior page returned")


def pack_cursor(*parts: str) -> str:
    """Pack ``parts`` into one opaque cursor token."""
    if any(_SEPARATOR in part for part in parts):
        raise ValueError("a cursor part may not hold a NUL character")
    packed = _SEPARATOR.join(parts).encode()
    return base64.urlsafe_b64encode(packed).decode("ascii").rstrip("=")


def decode_cursor[T](cursor: str, parts: int, decode: Callable[..., T]) -> T:
    """The position ``decode`` builds from the ``parts`` strings ``cursor`` packs.

    :class:`MalformedCursorError` when the token packs another number of parts or ``decode`` refuses them
    with a ``ValueError``.
    """
    try:
        return decode(*_unpack(cursor, parts))
    except ValueError as exc:
        raise MalformedCursorError from exc


def _unpack(cursor: str, parts: int) -> list[str]:
    raw = base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True)
    split = raw.decode().split(_SEPARATOR)
    if len(split) != parts:
        raise ValueError(f"the token packs {len(split)} parts, not {parts}")
    return split


def page_past[P, T](
    ordered: Sequence[tuple[P, T]], limit: int, past: Callable[[P], bool] | None
) -> tuple[list[T], P | None]:
    """The first ``limit`` items of ``ordered`` whose position is ``past`` the cursor, and the next page's cursor.

    ``ordered`` holds ``(position, item)`` pairs in the listing's order; ``past`` is ``None`` on the first
    page. The next cursor is the page's last position, ``None`` when no item lies past the page.
    """
    remaining = [pair for pair in ordered if past is None or past(pair[0])]
    following = remaining[limit - 1][0] if len(remaining) > limit else None
    return [item for _position, item in remaining[:limit]], following
