"""Fleet-wide mutual exclusion over a component's database — the advisory-lock seam.

A read-then-write every process of a multi-process deployment runs against ONE shared
database is atomic only under a lock the whole fleet shares. This module holds that
generic mutex: a transaction-scoped PostgreSQL advisory lock keyed by a caller-chosen
namespace plus a name, held for the body of an ``async with``.

Constraints the code cannot show:

* Transaction scope (``pg_advisory_xact_lock``) releases on the transaction end and on
  the connection close of any unwind, so a crashed or cancelled holder cannot wedge the
  fleet — there is no explicit unlock to miss.
* The lock runs on a DEDICATED one-shot pool, never a shared-pool checkout: the body
  does its own store work on the shared pool, which a checkout held across the body
  would starve (a single-connection deployment self-deadlocks).
* PostgreSQL keeps the ``(int, int)`` advisory-lock key space separate from the
  single-``bigint`` space, so these keys cannot collide with the migration runner's or
  the marketplace installer's bigint keys.
"""

from __future__ import annotations

import hashlib
from collections.abc import AsyncIterator, Collection
from contextlib import asynccontextmanager
from typing import Any

from tai42_kit.clients.impl.postgres import pinned_connection
from tai42_kit.db import component_store_settings

# The signed 32-bit range PostgreSQL's two-integer advisory-lock keys live in.
_INT32_BYTES = 4


def _name_lock_key(name: str) -> int:
    """The stable signed-int32 advisory-lock key for *name*.

    A cryptographic digest, not :func:`hash`: the builtin string hash is salted per
    process, so two workers would derive DIFFERENT keys for the same name and never
    exclude each other.
    """
    digest = hashlib.blake2b(name.encode("utf-8"), digest_size=_INT32_BYTES).digest()
    return int.from_bytes(digest, "big", signed=True)


async def take_name_locks_on(conn: Any, namespace: int, names: Collection[str]) -> None:
    """Take the fleet-wide ``(namespace, name)`` advisory lock of each of ``names`` on ``conn``'s open transaction.

    Held to the transaction's end. One statement takes them in key order, so two holders of
    overlapping names never deadlock; each acquire blocks as :func:`advisory_names_lock`'s does.
    ``conn`` is a connection, inside a transaction, of the database holding the fact the locks protect.
    """
    keys = sorted({_name_lock_key(name) for name in names})
    if keys:
        await conn.execute(
            "SELECT count(pg_advisory_xact_lock(%s, key)) FROM unnest(%s::int4[]) AS key", (namespace, keys)
        )


@asynccontextmanager
async def advisory_names_lock(component: str, namespace: int, names: Collection[str]) -> AsyncIterator[None]:
    """Hold the fleet-wide ``(namespace, name)`` advisory lock of each of ``names`` for the context body.

    One statement takes them, on ``component``'s database: the kit DB component whose database
    holds the fact the lock protects, so the lock binds no database its caller does not already use.

    *namespace* is a signed-int32 constant the calling feature owns, so two features
    locking the same name do not exclude each other. The acquire BLOCKS (it is not a
    ``try``): a second worker waits for the first and then observes the first's
    committed result, which is the whole point — a refusal would leave the waiter's
    work undone. The wait is bounded by the session ``statement_timeout`` the store's
    DSN carries, which surfaces a stuck holder as a loud error rather than a hang.

    The caller must have established that the component's store is configured; opening
    the lock connection is what a configured store means, and an unconfigured one
    fails loudly here rather than being silently skipped.
    """
    async with (
        pinned_connection(component_store_settings(component)) as conn,
        conn.transaction(),
    ):
        await take_name_locks_on(conn, namespace, names)
        yield


@asynccontextmanager
async def advisory_name_lock(component: str, namespace: int, name: str) -> AsyncIterator[None]:
    """The lock of :func:`advisory_names_lock` over the one name ``name``."""
    async with advisory_names_lock(component, namespace, (name,)):
        yield
