"""The session map of the records whose agent target opens a session per key, on a REAL Postgres.

A key's first fire opens a session of the acting principal with the record's ``origin``, and the map's entry
``(kind, name, key)`` names it, in the open's write; two first fires together, on two workers, open one. The lookup
passes over an entry whose session ended, is another principal's or is of another template, and the next open rewrites
it. An entry is removed with the session it names.

They run on the live backends of the harness in ``conftest.py``.
"""

from __future__ import annotations

import asyncio
import multiprocessing
import multiprocessing.connection
from collections.abc import AsyncIterator

import pytest
from tai42_contract.sessions import (
    AgentTemplateBody,
    AgentTemplateOwnership,
    SessionOrigin,
    SessionOriginKind,
    SessionOriginRecord,
)
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.postgres import pinned_connection
from tai42_kit.settings import reset_all_settings
from tai42_kit.time_testing import WAIT_TIMEOUT_S, poll_until
from tests.sessions._session_map_worker import first_fire_on_another_worker

import tai42_skeleton.db.locks as db_locks
import tai42_skeleton.versioning.store as versioning_store
from tai42_skeleton.authz.identity import DEPLOYMENT_IDENTITY
from tai42_skeleton.db.transactions import skeleton_transaction
from tai42_skeleton.operations.errors import LimitReachedError
from tai42_skeleton.operations.sessions import close_session
from tai42_skeleton.operations.sessions.session_map import RecordKeyClaim, map_entry
from tai42_skeleton.operations.sessions.session_open import record_key_session_opened
from tai42_skeleton.sessions.actor.running_holders import stop_holders
from tai42_skeleton.sessions.agent_sessions_lock import agent_sessions_lock
from tai42_skeleton.sessions.store import read_record
from tai42_skeleton.sessions.template_store import agent_template_store

from .conftest import SessionWorld, moment_past, walked

pytestmark = pytest.mark.integration

_KINDS: tuple[SessionOriginKind, ...] = ("route", "schedule", "hook")


def _claim(key: str, *, kind: SessionOriginKind = "route", name: str = "line") -> RecordKeyClaim:
    return RecordKeyClaim(kind=kind, name=name, key=key)


async def _another_template(world: SessionWorld) -> str:
    """A second template of the world's kind, its sessions removed with the world's."""
    other = f"{world.agent}-edited"
    await agent_template_store().create(
        other,
        AgentTemplateBody(kind=world.kind.name, instructions="be brief"),
        AgentTemplateOwnership(owner=DEPLOYMENT_IDENTITY.principal or "deployment"),
    )
    return other


async def _sessions_of(agent: str) -> int:
    async with skeleton_transaction() as conn:
        cursor = await conn.execute("SELECT count(*) FROM sessions WHERE agent = %s", (agent,))
        row = await cursor.fetchone()
    assert row is not None
    return int(row[0])


@pytest.mark.parametrize("kind", _KINDS)
async def test_a_first_fire_opens_a_session_with_its_origin_and_entry_and_the_next_goes_to_it(
    world: SessionWorld, kind: SessionOriginKind
) -> None:
    claim = _claim("alice", kind=kind)

    session_id = await record_key_session_opened(world.agent, claim)

    record = await read_record(session_id)
    assert record is not None
    assert record.origin == SessionOrigin(record=SessionOriginRecord(kind=kind, name="line"), key="alice")
    assert await map_entry(kind, "line", "alice") == session_id
    assert await record_key_session_opened(world.agent, claim) == session_id
    await world.until_event(session_id, "session.opened")


async def _lock_waiters() -> int:
    """The advisory locks of the world's database a backend waits for."""
    async with skeleton_transaction() as conn:
        cursor = await conn.execute(
            "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted "
            "AND database = (SELECT oid FROM pg_database WHERE datname = current_database())"
        )
        row = await cursor.fetchone()
    assert row is not None
    return int(row[0])


async def _reported(reader: multiprocessing.connection.Connection) -> tuple[str, str]:
    """What the other worker reported: ``("opened", <session id>)`` or ``("failed", <its failure>)``."""
    if not await asyncio.to_thread(reader.poll, WAIT_TIMEOUT_S):
        pytest.fail(f"the other worker reported nothing within {WAIT_TIMEOUT_S} s")
    return reader.recv()


@pytest.fixture
async def shared_template(world: SessionWorld, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    """A template of the world's kind in the real versioned store, under the real advisory lock: what two workers share.

    The suite points the versioned store and the advisory lock at in-process fakes, which another worker never sees.
    """
    monkeypatch.setattr(versioning_store, "client_ctx", client_ctx)
    monkeypatch.setattr(db_locks, "pinned_connection", pinned_connection)
    agent = f"{world.agent}-shared"
    await agent_template_store().create(
        agent,
        AgentTemplateBody(kind=world.kind.name, instructions="be brief"),
        AgentTemplateOwnership(owner=DEPLOYMENT_IDENTITY.principal or "deployment"),
    )
    try:
        yield agent
    finally:
        await stop_holders()
        async with skeleton_transaction() as conn:
            await conn.execute(
                "DELETE FROM run_index WHERE session_id IN (SELECT id FROM sessions WHERE agent = %s)", (agent,)
            )
            await conn.execute("DELETE FROM sessions WHERE agent = %s", (agent,))
            await conn.execute("DELETE FROM versioned_documents WHERE kind = %s AND name = %s", ("agent", agent))


async def test_two_first_fires_at_once_on_two_workers_open_one_session(
    world: SessionWorld, shared_template: str
) -> None:
    ctx = multiprocessing.get_context("spawn")
    reader, writer = ctx.Pipe(duplex=False)
    other = ctx.Process(
        target=first_fire_on_another_worker, args=(shared_template, world.kind.name, "route", "line", "bob", writer)
    )
    try:
        async with agent_sessions_lock(shared_template):
            other.start()
            writer.close()
            await poll_until(lambda: _other_waits(reader))
            ours = asyncio.ensure_future(record_key_session_opened(shared_template, _claim("bob")))
            await poll_until(lambda: _lock_waiters_at_least(2))
        status, theirs = await _reported(reader)
        assert status == "opened", theirs
        assert await ours == theirs
        assert await _sessions_of(shared_template) == 1
        assert await map_entry("route", "line", "bob") == theirs
        await poll_until(lambda: not other.is_alive())
    finally:
        if other.is_alive():
            other.kill()
            await poll_until(lambda: not other.is_alive())


async def _lock_waiters_at_least(count: int) -> bool:
    return await _lock_waiters() >= count


async def _other_waits(reader: multiprocessing.connection.Connection) -> bool:
    """Whether the other worker waits on the template's lock; a report it sent first, having ended, fails the test."""
    if reader.poll():
        pytest.fail(f"the other worker ended before it waited on the lock: {reader.recv()}")
    return await _lock_waiters_at_least(1)


async def test_one_name_and_key_on_each_kind_hold_a_session_each(world: SessionWorld) -> None:
    opened = [await record_key_session_opened(world.agent, _claim("a", kind=kind, name="a")) for kind in _KINDS]

    assert len(set(opened)) == len(_KINDS)
    assert [await map_entry(kind, "a", "a") for kind in _KINDS] == opened


@pytest.mark.parametrize("kind", _KINDS)
async def test_an_ended_session_is_passed_over_and_the_entry_rewritten(
    world: SessionWorld, kind: SessionOriginKind
) -> None:
    ended = await record_key_session_opened(world.agent, _claim("carol", kind=kind))
    await world.until_event(ended, "session.opened")
    await close_session(ended)
    await world.until_event(ended, "session.closed")

    opened = await record_key_session_opened(world.agent, _claim("carol", kind=kind))

    assert opened != ended
    assert await map_entry(kind, "line", "carol") == opened
    record = await read_record(ended)
    assert record is not None
    assert record.state == "closed"


@pytest.mark.parametrize("kind", _KINDS)
async def test_another_principal_s_session_is_passed_over_and_left_as_it_is(
    world: SessionWorld, kind: SessionOriginKind
) -> None:
    theirs = await record_key_session_opened(world.agent, _claim("dave", kind=kind))
    async with skeleton_transaction() as conn:
        await conn.execute("UPDATE sessions SET owner = 'previous-owner' WHERE id = %s", (theirs,))

    ours = await record_key_session_opened(world.agent, _claim("dave", kind=kind))

    assert ours != theirs
    assert await map_entry(kind, "line", "dave") == ours
    record = await read_record(theirs)
    assert record is not None
    assert record.owner == "previous-owner"


@pytest.mark.parametrize("kind", _KINDS)
async def test_another_template_s_session_is_passed_over_and_the_entry_rewritten(
    world: SessionWorld, kind: SessionOriginKind
) -> None:
    other = await _another_template(world)
    previous = await record_key_session_opened(world.agent, _claim("frank", kind=kind))
    await world.until_event(previous, "session.opened")

    try:
        edited = await record_key_session_opened(other, _claim("frank", kind=kind))

        assert edited != previous
        assert await map_entry(kind, "line", "frank") == edited
        opened = await read_record(edited)
        assert opened is not None
        assert opened.agent == other
        kept = await read_record(previous)
        assert kept is not None
        assert kept.agent == world.agent
    finally:
        async with skeleton_transaction() as conn:
            await conn.execute("DELETE FROM sessions WHERE agent = %s", (other,))


async def test_the_open_sessions_limit_refuses_a_key_s_first_fire(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    await record_key_session_opened(world.agent, _claim("gina"))
    monkeypatch.setenv("TAI_SESSIONS_MAX_OPEN_PER_PERSON", "1")
    reset_all_settings()

    with pytest.raises(LimitReachedError, match=r"; the limit is 1\. Close one to open another\.$"):
        await record_key_session_opened(world.agent, _claim("hank"))

    assert await map_entry("route", "line", "hank") is None


async def test_the_retention_removes_the_entry_with_its_session(world: SessionWorld) -> None:
    session_id = await record_key_session_opened(world.agent, _claim("erin"))
    await world.until_event(session_id, "session.opened")
    await world.released(session_id)
    await moment_past(session_id, "expires_at")
    await walked(session_id)
    await world.until_event(session_id, "session.expired")
    await world.released(session_id)
    await moment_past(session_id, "removal_at")
    await moment_past(session_id, "idle")
    await walked(session_id)
    await world.until_removed(session_id)

    assert await map_entry("route", "line", "erin") is None
