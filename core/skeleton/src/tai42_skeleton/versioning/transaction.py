"""The one transaction several stores of the skeleton database write in, and the cursor a write in it takes."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from typing import Any, cast

from tai42_contract.versioning import VersionedStoreTransaction


@dataclass(frozen=True)
class PgTransaction:
    """The concrete unit-of-work handle: the single pooled connection every write in the scope shares.

    They commit or roll back together.
    """

    conn: Any


@asynccontextmanager
async def write_cursor(
    tx: VersionedStoreTransaction | None, pool: Callable[[], AbstractAsyncContextManager[Any]]
) -> AsyncIterator[Any]:
    """A cursor for one write: on ``tx``'s connection, its commit ``tx``'s own, else in a transaction of its own.

    ``pool`` opens the connection pool the write's own transaction runs on; a write in ``tx`` opens none.
    """
    if tx is not None:
        async with cast("PgTransaction", tx).conn.cursor() as cur:
            yield cur
        return
    async with pool() as opened, opened.connection() as conn, conn.transaction(), conn.cursor() as cur:
        yield cur
