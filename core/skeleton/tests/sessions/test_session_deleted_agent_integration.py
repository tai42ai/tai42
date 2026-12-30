"""A session whose agent was deleted with its owner's account, on a REAL Postgres, the versioned documents' store too.

The session is another account's, and nobody holds it when its next act comes.
"""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from tai42_contract.ownership import RecordOutOfReachError
from tai42_contract.sessions import AgentTemplate, AgentTemplateBody, AgentTemplateOwnership

from tai42_skeleton.db.transactions import skeleton_transaction
from tai42_skeleton.operations.sessions import close_session, fork_session, move_session_version, open_session
from tai42_skeleton.operations.sessions.template_ownership import agent_template_registration
from tai42_skeleton.sessions.actor import workers
from tai42_skeleton.sessions.actor.running_holders import held_here
from tai42_skeleton.sessions.store import read_record
from tai42_skeleton.sessions.template_store import agent_template_store
from tai42_skeleton.versioning import store as versioning_store

from .conftest import SessionWorld, moment_past, until_commands_done, walked

pytestmark = pytest.mark.integration

#: The store's own client, read before any test's fake takes its place.
_REAL_CLIENT = versioning_store.client_ctx

_MAKER = "maker"


#: The retention an agent of the maker's sets for itself.
_OWN_RETENTION = timedelta(hours=1)


@pytest.fixture
async def shared_agent(world: SessionWorld, monkeypatch: pytest.MonkeyPatch) -> str:
    """The name of an agent of the maker's, shared with everyone, at its second version in the real store."""
    monkeypatch.setattr(versioning_store, "client_ctx", _REAL_CLIENT)
    return await _shared_agent(world, None)


@pytest.fixture
async def shared_agent_with_a_retention(world: SessionWorld, monkeypatch: pytest.MonkeyPatch) -> str:
    """The name of an agent as ``shared_agent``'s, each version with ``_OWN_RETENTION``."""
    monkeypatch.setattr(versioning_store, "client_ctx", _REAL_CLIENT)
    return await _shared_agent(world, int(_OWN_RETENTION.total_seconds()))


async def _shared_agent(world: SessionWorld, retention_seconds: int | None) -> str:
    name = f"shared-{uuid.uuid4().hex[:8]}"
    body = AgentTemplateBody(kind=world.kind.name, instructions="be brief", retention_seconds=retention_seconds)
    ownership = AgentTemplateOwnership(owner=_MAKER, visibility="shared", shared_with="*")
    await agent_template_store().create(name, body, ownership)
    await agent_template_store().save_version(name, body)
    world.naming_agents.append(name)
    return name


async def _deleted_with_its_owner(name: str) -> None:
    """Delete agent ``name`` as the end of its owner's account does."""
    remove_with_owner = agent_template_registration().remove_with_owner
    assert remove_with_owner is not None
    assert await remove_with_owner(_MAKER, [name]) == [name]


async def _unheld_session_of_a_deleted_agent(world: SessionWorld, agent: str) -> str:
    """An open session of ``agent`` that nobody holds, its agent deleted since; its id."""
    session_id = await _open_session_nobody_holds(world, agent)
    await _deleted_with_its_owner(agent)
    return session_id


async def _holder_of(session_id: str) -> str | None:
    async with skeleton_transaction() as conn:
        cursor = await conn.execute("SELECT holder FROM sessions WHERE id = %s", (session_id,))
        (holder,) = await cursor.fetchone()
    return holder


async def test_its_turn_is_refused_with_the_agent_s_name_and_the_session_stands(
    world: SessionWorld, shared_agent: str
) -> None:
    session_id = await _unheld_session_of_a_deleted_agent(world, shared_agent)

    assert (await world.send(session_id, "hello"))["turn"] is None

    (refused,) = await world.until_event(session_id, "error")
    assert (refused.turn, refused.data) == (
        0,
        {"code": "held_name_gone", "message": f"agent {shared_agent} does not exist (deleted)"},
    )
    await until_commands_done(world, session_id, "input")
    await world.released(session_id)
    assert await world.state(session_id) == "idle"


async def test_its_close_closes_it_and_its_retention_removes_it(world: SessionWorld, shared_agent: str) -> None:
    session_id = await _unheld_session_of_a_deleted_agent(world, shared_agent)

    await close_session(session_id)
    await world.until_event(session_id, "session.closed")
    await world.released(session_id)
    assert await world.state(session_id) == "closed"

    await moment_past(session_id, "removal_at")
    await walked(session_id)
    await world.until_removed(session_id)


async def _open_session_nobody_holds(world: SessionWorld, agent: str) -> str:
    """An open session of ``agent`` that nobody holds; its id."""
    session_id = str((await open_session(agent=agent))["id"])
    await world.until_event(session_id, "session.opened")
    await world.released(session_id)
    return session_id


@pytest.mark.parametrize("deleted", [False, True])
async def test_its_close_keeps_it_for_its_agent_s_own_retention(
    world: SessionWorld, shared_agent_with_a_retention: str, deleted: bool
) -> None:
    session_id = await _open_session_nobody_holds(world, shared_agent_with_a_retention)
    if deleted:
        await _deleted_with_its_owner(shared_agent_with_a_retention)

    await close_session(session_id)
    await world.until_event(session_id, "session.closed")

    record = await read_record(session_id)
    assert record is not None
    assert record.closed_at is not None
    assert record.removal_at is not None
    assert record.removal_at - record.closed_at == _OWN_RETENTION


@pytest.mark.parametrize("deleted", [False, True])
async def test_its_expiry_keeps_it_for_its_agent_s_own_retention(
    world: SessionWorld, shared_agent_with_a_retention: str, deleted: bool
) -> None:
    session_id = await _open_session_nobody_holds(world, shared_agent_with_a_retention)
    if deleted:
        await _deleted_with_its_owner(shared_agent_with_a_retention)
    await moment_past(session_id, "expires_at")

    await walked(session_id)
    await world.until_event(session_id, "session.expired")

    record = await read_record(session_id)
    assert record is not None
    assert record.removal_at is not None
    assert record.removal_at - record.expires_at == _OWN_RETENTION


async def test_a_deleted_agent_is_still_refused_to_an_open_a_fork_and_a_move(
    world: SessionWorld, shared_agent: str
) -> None:
    session_id = await _unheld_session_of_a_deleted_agent(world, shared_agent)

    with pytest.raises(RecordOutOfReachError):
        await open_session(agent=shared_agent)
    with pytest.raises(RecordOutOfReachError):
        await fork_session(session_id)
    with pytest.raises(RecordOutOfReachError):
        await move_session_version(session_id, 1)


async def test_a_holder_that_fails_to_start_leaves_no_hold_and_the_next_command_takes_it_at_once(
    world: SessionWorld, shared_agent: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = await _unheld_session_of_a_deleted_agent(world, shared_agent)

    async def unreadable(name: str, version: int) -> AgentTemplate:
        raise ConnectionError("the store is down")

    with monkeypatch.context() as patched:
        patched.setattr(workers, "held_template_at", unreadable)
        with pytest.raises(ConnectionError, match="the store is down"):
            await close_session(session_id)
    assert (await _holder_of(session_id), held_here(session_id)) == (None, None)

    await walked(session_id)
    await world.until_event(session_id, "session.closed")
