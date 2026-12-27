"""The transaction of an attachment write, which evicts the jq library once it is committed.

The jq library holds a function of every attachment, so it is stale in every process once an attachment changed.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar


class _Transaction:
    """One open transaction; ``attachments_changed`` once a statement of it wrote an attachment."""

    attachments_changed = False


_open: ContextVar[_Transaction | None] = ContextVar("tai42_states_store_transaction", default=None)


@asynccontextmanager
async def configuration_write() -> AsyncIterator[None]:
    """Hold one transaction, opened and ended inside the block; evict the library after it if it wrote an attachment."""
    transaction = _Transaction()
    token = _open.set(transaction)
    try:
        yield
    finally:
        _open.reset(token)
    if transaction.attachments_changed:
        from tai42_skeleton.jq_library.evictions import evict_library

        await evict_library()


def attachments_changed() -> None:
    """Mark the open transaction as one that wrote an attachment."""
    transaction = _open.get()
    if transaction is None:
        raise AssertionError("an attachment is written inside a store transaction")
    transaction.attachments_changed = True
