"""The transaction of a write the jq library depends on, which evicts the library once it is committed.

The library holds a function of every attachment, and who may call one is read from the ownership of its state and of
its template: it is stale in every process once an attachment or one of those ownerships changed.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar


class _Transaction:
    """One open transaction; ``library_changed`` once a statement of it wrote what the jq library depends on."""

    library_changed = False


_open: ContextVar[_Transaction | None] = ContextVar("tai42_states_store_transaction", default=None)


@asynccontextmanager
async def configuration_write() -> AsyncIterator[None]:
    """Hold one transaction, opened and ended inside the block; evict the jq library after it if it changed it."""
    transaction = _Transaction()
    token = _open.set(transaction)
    try:
        yield
    finally:
        _open.reset(token)
    if transaction.library_changed:
        from tai42_skeleton.jq_library.evictions import evict_library

        await evict_library()


def library_changed() -> None:
    """Mark the open transaction as one that wrote what the jq library depends on."""
    transaction = _open.get()
    if transaction is None:
        raise AssertionError("what the jq library depends on is written inside a store transaction")
    transaction.library_changed = True
