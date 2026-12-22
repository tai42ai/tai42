"""The sessions' walk: once per interval, every session not yet removed, acted on by a command its holder executes.

A tick walks only while a sandbox provider and the skeleton store back sessions, read at the tick. Its lock, a Redis
``SET NX PX`` of the interval's length, spares a second worker's loop a walk inside one interval and holds nothing once
a walk outlasts it: the session's hold, its fence and each command's precondition read at execution keep two walks
from both acting on one session. Per session, in order: past its deadline, the ``expire``; idle with its compute up,
the ``sleep``; held by nobody with something to hold, its take-over by this worker; past its ``removal_at``,
``closed`` or ``expired``, the ``remove``. A walk that wrote a command is a sender: it tries the hold after the write,
as every sender does. A failure on one session is that session's, logged, and the walk goes on; a failure outside a
session's command raises and the loop restarts at the next tick.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
from datetime import UTC, datetime
from typing import Final

from tai42_contract.app import tai42_app
from tai42_contract.sessions import SessionRecord
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.redis import RedisClient
from tai42_kit.db import component_store_configured

from tai42_skeleton.db.discovery import SKELETON_COMPONENT
from tai42_skeleton.sessions.actor.compute import compute_state
from tai42_skeleton.sessions.actor.workers import hold_and_serve
from tai42_skeleton.sessions.ended import deadline_passed_unwritten
from tai42_skeleton.sessions.idle import idle_by_record
from tai42_skeleton.sessions.settings import sessions_settings
from tai42_skeleton.sessions.store import RECORD_COLUMNS, record_of, sessions_read
from tai42_skeleton.sessions.writes import session_write

logger = logging.getLogger(__name__)

_LOCK_KEY: Final = "tai42:sessions:walk"

_WALK_SQL: Final = f"SELECT {RECORD_COLUMNS} FROM sessions ORDER BY id"  # noqa: S608 -- constant fragment

_PENDING_SQL: Final = "SELECT kind FROM session_commands WHERE session_id = %s AND done_at IS NULL"


async def _walk_lock(interval: int) -> bool:
    async with client_ctx(RedisClient, sessions_settings().redis) as redis:
        return bool(await redis.set(_LOCK_KEY, secrets.token_hex(8), nx=True, px=interval * 1000))


async def _sessions() -> list[SessionRecord]:
    async with sessions_read() as conn:
        cursor = await conn.execute(_WALK_SQL)
        return [record_of(row) for row in await cursor.fetchall()]


async def _pending_kinds(session_id: str) -> set[str]:
    async with sessions_read() as conn:
        cursor = await conn.execute(_PENDING_SQL, (session_id,))
        return {row[0] for row in await cursor.fetchall()}


async def _write_command(session_id: str, kind: str) -> None:
    async with session_write() as write:
        await write.write_command(session_id, kind, {})


def _unheld(record: SessionRecord, now: datetime) -> bool:
    return record.holder is None or (record.lease_until is not None and record.lease_until < now)


async def walk_session(record: SessionRecord, now: datetime) -> None:
    """Decide one session's commands this walk and, where nobody holds it, take it.

    A command it writes makes it a sender: it tries the hold after the write, whatever its listing read of the holder.
    """
    pending = await _pending_kinds(record.id)
    wrote = False
    if deadline_passed_unwritten(record, now) and "expire" not in pending:
        await _write_command(record.id, "expire")
        pending.add("expire")
        wrote = True
    elif (
        record.state != "closed"
        and "sleep" not in pending
        and idle_by_record(record, now)
        and not pending
        and await compute_state(record.sandbox_session_id) == "running"
    ):
        await _write_command(record.id, "sleep")
        pending.add("sleep")
        wrote = True
    if (
        record.state in {"closed", "expired"}
        and record.removal_at is not None
        and record.removal_at <= now
        and "remove" not in pending
    ):
        await _write_command(record.id, "remove")
        pending.add("remove")
        wrote = True
    something = (
        bool(pending)
        or record.state in {"opening", "running", "waiting", "closing"}
        or bool(record.open_work)
        or (record.keep_running and await compute_state(record.sandbox_session_id) == "running")
    )
    forked_opening = record.forked_from is not None and record.state == "opening"
    if something and not forked_opening and (wrote or _unheld(record, now)):
        await hold_and_serve(record.id)


async def walk_once() -> None:
    """One walk over every session not yet removed, where sessions are backed and this worker took the walk's lock."""
    if tai42_app.sandboxes.sandbox is None or not component_store_configured(SKELETON_COMPONENT):
        return
    interval = sessions_settings().reap_interval_seconds
    if not await _walk_lock(interval):
        return
    now = datetime.now(UTC)
    for record in await _sessions():
        try:
            await walk_session(record, now)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.error("sessions walk: session %s failed this walk; the walk goes on", record.id, exc_info=True)


async def run_sessions_reap_loop() -> None:
    """Run the walk once per ``TAI_SESSIONS_REAP_INTERVAL_SECONDS`` until cancelled."""
    while True:
        await asyncio.sleep(sessions_settings().reap_interval_seconds)
        try:
            await walk_once()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.error("sessions walk failed; the loop restarts at the next tick", exc_info=True)


__all__ = ["run_sessions_reap_loop", "walk_once", "walk_session"]
