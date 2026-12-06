"""The page-size bound and the malformed-cursor refusal every paged read door shares; each caller passes its own cap."""

from __future__ import annotations

from tai42_skeleton.operations.errors import BadRequestError

#: The refusal of a ``?cursor=`` that is no ``next_cursor`` a page of the listing answered.
MALFORMED_CURSOR = "'cursor' is malformed; use only a next_cursor a prior page returned"


def page_limit(page_size: int, *, max_page_size: int) -> int:
    """The number of rows a page holds: ``page_size`` capped at ``max_page_size``, never refused above it.

    A page size below 1 is a ``BadRequestError``.
    """
    if page_size < 1:
        raise BadRequestError(f"page_size must be >= 1, got page_size={page_size}")
    return min(page_size, max_page_size)
