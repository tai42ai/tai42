"""The address -> session map of a route whose agent target opens a session per address, on a REAL Postgres.

An address's first message opens a session of the acting principal with the record's ``origin`` the route and the
address, and the map's entry names it, in the open's write; two first messages together open one. The lookup passes
over an entry whose session ended or is another principal's, and the next open rewrites it. An entry is removed with
the session it names.

They run on the live backends of the harness in ``conftest.py``.
"""

from __future__ import annotations

import asyncio

import pytest
from tai42_contract.sessions import SessionOrigin

from tai42_skeleton.db.transactions import skeleton_transaction
from tai42_skeleton.operations.sessions import close_session
from tai42_skeleton.operations.sessions.address_sessions import AddressClaim, address_entry
from tai42_skeleton.operations.sessions.session_open import address_session_opened
from tai42_skeleton.sessions.store import read_record

from .conftest import SessionWorld

pytestmark = pytest.mark.integration


def _claim(address: str = "alice") -> AddressClaim:
    return AddressClaim(route="line", address=address, origin=SessionOrigin(route="line", address=address))


async def test_a_first_message_opens_a_session_with_its_origin_and_the_next_goes_to_it(world: SessionWorld) -> None:
    session_id = await address_session_opened(world.agent, _claim())

    record = await read_record(session_id)
    assert record is not None
    assert record.origin == SessionOrigin(route="line", address="alice")
    assert await address_entry("line", "alice") == session_id
    assert await address_session_opened(world.agent, _claim()) == session_id
    await world.until_event(session_id, "session.opened")


async def test_two_first_messages_at_once_open_one_session(world: SessionWorld) -> None:
    first, second = await asyncio.gather(
        address_session_opened(world.agent, _claim("bob")), address_session_opened(world.agent, _claim("bob"))
    )

    assert first == second
    async with skeleton_transaction() as conn:
        cursor = await conn.execute("SELECT count(*) FROM sessions WHERE agent = %s", (world.agent,))
        (count,) = await cursor.fetchone()
    assert count == 1


async def test_an_ended_session_is_passed_over_and_the_entry_rewritten(world: SessionWorld) -> None:
    ended = await address_session_opened(world.agent, _claim("carol"))
    await world.until_event(ended, "session.opened")
    await close_session(ended)
    await world.until_event(ended, "session.closed")

    opened = await address_session_opened(world.agent, _claim("carol"))

    assert opened != ended
    assert await address_entry("line", "carol") == opened
    record = await read_record(ended)
    assert record is not None
    assert record.state == "closed"


async def test_another_principal_s_session_is_passed_over_and_left_as_it_is(world: SessionWorld) -> None:
    theirs = await address_session_opened(world.agent, _claim("dave"))
    async with skeleton_transaction() as conn:
        await conn.execute("UPDATE sessions SET owner = 'previous-owner' WHERE id = %s", (theirs,))

    ours = await address_session_opened(world.agent, _claim("dave"))

    assert ours != theirs
    assert await address_entry("line", "dave") == ours
    record = await read_record(theirs)
    assert record is not None
    assert record.owner == "previous-owner"


async def test_an_entry_is_removed_with_its_session(world: SessionWorld) -> None:
    session_id = await address_session_opened(world.agent, _claim("erin"))
    async with skeleton_transaction() as conn:
        await conn.execute("DELETE FROM sessions WHERE id = %s", (session_id,))

    assert await address_entry("line", "erin") is None
