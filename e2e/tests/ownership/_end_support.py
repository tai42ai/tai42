"""An ended principal's act as the set observes it: its record in the stack's Postgres, the act held at its vendor
revoke or at its pass, and the tells its readers' feeds hold.

The fake sign-in service holds every vendor revoke while asked to; an end whose principal holds a signed-in
connection then waits inside its revoke step, under its share of the principal guard's lock, so an act sent then
queues behind that step and lands before the pass. A record the set locks as an owned record's writer locks it
holds an end's pass of it at that lock, every earlier step written and nothing outside the stack's Postgres held.
Named ``_end_support`` so its basename never collides with another suite's helper module under prepend import mode.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Coroutine
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from tai42_skeleton.ownership.record_lock import lock_owned_records

from tai42_e2e import wait_absent_async, wait_for_async
from tai42_e2e.connections import connect_oauth, set_vendor_app, vendor_app_path
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.manifests import OWNERSHIP_COMPLETE_INTERVAL_SECONDS
from tai42_e2e.oauth_idp import OAuthIdp
from tai42_e2e.session_deadline import SESSION_DEADLINE
from tai42_e2e.session_store import stored_events
from tai42_e2e.stack import TaiStack
from tai42_e2e.stack_postgres import connect_stack_postgres, connect_stack_postgres_async
from tai42_e2e_kinds.names import SIGNIN_CONNECTOR

#: The completer takes an owed step or tell within one interval; the wait allows two and the reads around them.
COMPLETER_DEADLINE = 2 * OWNERSHIP_COMPLETE_INTERVAL_SECONDS + 10.0

#: How long an act held behind another is watched not to land.
_QUEUED_WINDOW_SECONDS = 2.0


@dataclass(frozen=True)
class EndRecord:
    """One ``principal_ends`` record: its act, its receiving administrator, whether its steps are done, whether a
    worker holds it, whether its administrators and its principal are told, and each connection its revoke step
    tallied with the vendor's answer."""

    kind: str
    administrator: str
    done: bool
    held: bool
    administrator_told: bool
    owner_told: bool
    revoked: tuple[tuple[str, str | None], ...]


def end_records(stack: TaiStack, principal: str) -> list[EndRecord]:
    """The ends of ``principal``, in the order they were written."""
    with connect_stack_postgres(stack.resources) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT kind, administrator, done_at IS NOT NULL, holder IS NOT NULL, administrator_told_at IS NOT NULL,"
            " owner_told_at IS NOT NULL, revoked FROM principal_ends WHERE principal = %s ORDER BY written_at",
            (principal,),
        )
        return [
            EndRecord(*values, revoked=tuple((item["name"], item["vendor_revocation"]) for item in revoked))
            for *values, revoked in cur.fetchall()
        ]


def end_rows(stack: TaiStack, principal: str) -> list[tuple[str, bool]]:
    """The ends of ``principal``: their act and whether their steps are done."""
    return [(record.kind, record.done) for record in end_records(stack, principal)]


async def session_removed(stack: TaiStack, session_id: str) -> None:
    """Return once the session, which logged events of record, is gone from the stack's Postgres, its log with it."""

    async def gone() -> bool:
        return not stored_events(stack, session_id)

    await wait_for_async(gone, deadline=SESSION_DEADLINE, message=f"session {session_id} was never removed")


async def tells_of(reader: ApiClient, opening: str, closing: str) -> list[dict[str, Any]]:
    """The records of ``reader``'s feed reading ``opening … closing``."""
    listing = (await reader.get("/api/notifications"))["notifications"]
    return [note for note in listing if note["message"].startswith(opening) and note["message"].endswith(closing)]


async def told_once_between(reader: ApiClient, opening: str, closing: str) -> dict[str, Any]:
    """The one record of ``reader``'s feed reading ``opening … closing``, read within the completer's interval and
    never a second one after it."""

    async def landed() -> list[dict[str, Any]]:
        return await tells_of(reader, opening, closing)

    (record,) = await wait_for_async(landed, deadline=COMPLETER_DEADLINE, message=f"never told {opening}…{closing}")

    async def twice() -> list[dict[str, Any]] | None:
        found = await tells_of(reader, opening, closing)
        return found if len(found) > 1 else None

    await wait_absent_async(twice, window=2 * OWNERSHIP_COMPLETE_INTERVAL_SECONDS, message="told twice")
    return record


async def told_nothing_between(reader: ApiClient, opening: str, closing: str) -> None:
    """``reader``'s feed holds no record reading ``opening … closing`` over two completer intervals."""

    async def told() -> list[dict[str, Any]]:
        return await tells_of(reader, opening, closing)

    await wait_absent_async(told, window=2 * OWNERSHIP_COMPLETE_INTERVAL_SECONDS, message="told while owed nothing")


@asynccontextmanager
async def signin_vendor_app(root: ApiClient) -> AsyncIterator[None]:
    """The sign-in connector's vendor app set for the block, so a connection of it signs in and revokes at the
    stub sign-in service."""
    await set_vendor_app(root, SIGNIN_CONNECTOR)
    try:
        yield
    finally:
        await root.delete(vendor_app_path(SIGNIN_CONNECTOR))


async def signed_in_connection(api: ApiClient) -> str:
    """A connection of the sign-in connector ``api``'s principal signs in, whose end revokes it at the vendor."""
    return await connect_oauth(api, api, SIGNIN_CONNECTOR, way="signin")


@asynccontextmanager
async def end_held_at_its_revoke(idp: OAuthIdp, act: Coroutine[Any, Any, Any]) -> AsyncIterator[asyncio.Future[Any]]:
    """The end ``act`` started with every vendor revoke held, yielded once it waits inside its revoke step; the
    revoke is let go as the block exits, and the caller awaits the yielded act after it."""
    idp.hold_revocations()
    try:
        ending = asyncio.ensure_future(act)

        async def revoke_waiting() -> bool:
            return idp.waiting_revocations > 0

        await wait_for_async(revoke_waiting, deadline=30.0, message="the end never reached the vendor's revoke")
        yield ending
    finally:
        idp.release_revocations()


@asynccontextmanager
async def end_held_at_its_pass(
    stack: TaiStack, kind: str, name: str, act: Coroutine[Any, Any, Any]
) -> AsyncIterator[asyncio.Future[Any]]:
    """The end ``act`` started with ``kind``'s record ``name`` locked as its writers lock it, yielded once its pass
    waits on that lock; the lock is let go as the block exits, and the caller awaits the yielded act after it."""
    async with await connect_stack_postgres_async(stack.resources) as conn, conn.transaction():
        await lock_owned_records(conn, kind, [name])
        ending = asyncio.ensure_future(act)

        async def pass_waiting() -> bool:
            cursor = await conn.execute(
                "SELECT count(*) FROM pg_stat_activity WHERE %s = ANY(pg_blocking_pids(pid))", (conn.info.backend_pid,)
            )
            (waiting,) = await cursor.fetchone() or (0,)
            return waiting > 0

        await wait_for_async(pass_waiting, deadline=30.0, message="the end never reached the pass of its record")
        yield ending


async def queued(act: Awaitable[Any], what: str) -> asyncio.Future[Any]:
    """``act`` sent, and seen not to land while the end it queues behind is held."""
    sent = asyncio.ensure_future(act)

    async def landed() -> bool:
        return sent.done()

    await wait_absent_async(landed, window=_QUEUED_WINDOW_SECONDS, message=f"{what} did not wait for the held step")
    return sent


__all__ = [
    "COMPLETER_DEADLINE",
    "EndRecord",
    "end_held_at_its_pass",
    "end_held_at_its_revoke",
    "end_records",
    "end_rows",
    "queued",
    "session_removed",
    "signed_in_connection",
    "signin_vendor_app",
    "tells_of",
    "told_nothing_between",
    "told_once_between",
]
