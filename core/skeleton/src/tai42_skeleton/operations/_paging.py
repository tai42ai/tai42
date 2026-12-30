"""The page window the paged read doors share: its request fields, its size bound and its cursor refusals."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Annotated, Any

from pydantic import Field
from tai42_kit.utils.keyset_paging import MalformedCursorError

from tai42_skeleton.operations.errors import BadRequestError

#: The ``cursor`` a paged read's request names, ``None`` on a first page.
PageCursor = Annotated[str | None, Field(description="The `next_cursor` of the page before; absent for the first.")]


def page_size_field(rows: str, default: int) -> Any:
    """The ``page_size`` field of a paged read's request: ``default`` of ``rows`` where it names none."""
    return Field(
        default=default,
        description=f"{rows} per page. A value over the door's largest page is capped, never refused.",
    )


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


def kind_name_position(after_kind: str | None, after_name: str | None) -> tuple[str, str] | None:
    """The position a page in kind then name order begins after, ``None`` on a first page; one half alone is refused."""
    if after_kind is None and after_name is None:
        return None
    if after_kind is None or after_name is None:
        raise BadRequestError("after_kind and after_name are given together")
    return after_kind, after_name
