"""The page-size bound and the malformed-cursor refusal every paged read door shares; each caller passes its own cap."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager

from tai42_kit.utils.keyset_paging import MalformedCursorError

from tai42_skeleton.operations.errors import BadRequestError


def page_limit(page_size: int, *, max_page_size: int) -> int:
    """The number of rows a page holds: ``page_size`` capped at ``max_page_size``, never refused above it.

    A page size below 1 is a ``BadRequestError``.
    """
    if page_size < 1:
        raise BadRequestError(f"page_size must be >= 1, got page_size={page_size}")
    return min(page_size, max_page_size)


@contextmanager
def cursor_refusal() -> Iterator[None]:
    """Answer a cursor no page returned, decoded anywhere inside the block, as the door's ``BadRequestError``."""
    try:
        yield
    except MalformedCursorError as exc:
        raise BadRequestError(str(exc)) from exc


def read_cursor[P](cursor: str | None, decode: Callable[[str], P]) -> P | None:
    """The position ``cursor`` names, ``None`` on a first page; a cursor no page returned is refused."""
    if cursor is None:
        return None
    with cursor_refusal():
        return decode(cursor)
