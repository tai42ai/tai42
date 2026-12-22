"""The lock every writer of an owned record holds on it while it reads, decides and writes it.

The administrator's three acts, an ended principal's pass and the owner's write of an existing
record take it on the transaction of the share of the principal guard's lock they run under,
before they read the record, so each decides on the record as the writer before it left it and no
two of them write one record at once. It is released with the share.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Collection
from contextlib import asynccontextmanager
from typing import Any

from tai42_skeleton.access_control.principals_mixin import SharedPrincipalGuard
from tai42_skeleton.access_control.store import access_control_store
from tai42_skeleton.db.lock_keys import OWNED_RECORD_LOCK_NAMESPACE
from tai42_skeleton.db.locks import take_name_locks_on


async def lock_owned_records(conn: Any, kind: str, names: Collection[str]) -> None:
    """Lock each of ``kind``'s records ``names`` on ``conn``'s transaction till it ends, in one statement."""
    await take_name_locks_on(conn, OWNED_RECORD_LOCK_NAMESPACE, [f"{kind}/{name}" for name in names])


@asynccontextmanager
async def records_locked_under_share(kind: str, names: Collection[str]) -> AsyncIterator[SharedPrincipalGuard]:
    """A share of the principal guard's lock with ``kind``'s records ``names`` locked on its transaction.

    The writer reads the records, decides and writes inside the block; an end waits for it.
    """
    async with access_control_store().shared_guard_txn(()) as share:
        await lock_owned_records(share.connection, kind, names)
        yield share


__all__ = ["lock_owned_records", "records_locked_under_share"]
