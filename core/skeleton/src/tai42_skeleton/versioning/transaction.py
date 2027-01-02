"""The one transaction several stores of the skeleton database write in, and the cursor a write in it takes."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, cast

from tai42_contract.versioning import VersionedStoreTransaction

from tai42_skeleton.db.transactions import skeleton_transaction


@dataclass(frozen=True)
class PgTransaction:
    """The concrete unit-of-work handle: the single pooled connection every write in the scope shares.

    They commit or roll back together.
    """

    conn: Any


@asynccontextmanager
async def write_cursor(tx: VersionedStoreTransaction | None) -> AsyncIterator[Any]:
    """A cursor for one write: on ``tx``'s connection, its commit ``tx``'s own, else in a transaction of its own."""
    if tx is not None:
        async with cast("PgTransaction", tx).conn.cursor() as cur:
            yield cur
        return
    async with skeleton_transaction() as conn, conn.cursor() as cur:
        yield cur
