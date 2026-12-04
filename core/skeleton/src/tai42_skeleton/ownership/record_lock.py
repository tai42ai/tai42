"""The lock an act that rewrites another principal's records holds on each of them while it decides and writes.

The administrator's three acts and an ended principal's pass take it on the transaction of the
share of the principal guard's lock they run under, before they read the record, so each decides
on the record as the act before it left it and no two of them write one record at once. It is
released with the share.
"""

from __future__ import annotations

from collections.abc import Collection
from typing import Any

from tai42_skeleton.db.lock_keys import OWNED_RECORD_LOCK_NAMESPACE
from tai42_skeleton.db.locks import take_name_locks_on


async def lock_owned_records(conn: Any, kind: str, names: Collection[str]) -> None:
    """Lock each of ``kind``'s records ``names`` on ``conn``'s transaction till it ends, in one statement."""
    await take_name_locks_on(conn, OWNED_RECORD_LOCK_NAMESPACE, [f"{kind}/{name}" for name in names])


__all__ = ["lock_owned_records"]
