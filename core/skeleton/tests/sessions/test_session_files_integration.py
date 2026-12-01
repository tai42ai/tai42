"""The files door on a REAL Postgres and Redis: the state decides, the compute is woken by a command, the clock moves.

OPT-IN (the harness in ``conftest.py``).
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from tai42_skeleton.operations.errors import BadRequestError, ConflictError, NotFoundError
from tai42_skeleton.operations.sessions import close_session, open_session, session_files
from tai42_skeleton.operations.sessions.session_files import get_session_file, list_session_files, put_session_file
from tai42_skeleton.sessions.actor.compute import ComputeState
from tai42_skeleton.sessions.reaper import walk_session
from tai42_skeleton.sessions.store import read_record, sessions_transaction

from .conftest import SessionWorld

pytestmark = pytest.mark.integration


async def _past(session_id: str, sql: str) -> None:
    async with sessions_transaction() as conn:
        await conn.execute(sql, (session_id,))


async def test_a_put_a_get_and_a_listing_on_a_running_compute_move_the_files_clock(world: SessionWorld) -> None:
    session_id = await world.opened()
    before = datetime.now(UTC)
    assert await put_session_file(session_id, "notes.txt", b"hello", directory=False) == {
        "path": "notes.txt",
        "bytes": 5,
    }
    assert await get_session_file(session_id, "notes.txt", directory=False) == b"hello"
    names = [entry.name for entry in await list_session_files(session_id, ".")]
    assert {"notes.txt", "AGENTS.md"} <= set(names)
    record = await read_record(session_id)
    assert record is not None
    assert record.last_files_at is not None
    assert record.last_files_at >= before


async def test_a_put_right_after_the_open_lands_once_the_open_brought_the_compute_up(world: SessionWorld) -> None:
    view = await open_session(agent=world.agent)
    await put_session_file(str(view["id"]), "early.txt", b"x", directory=False)
    assert world.sandbox.workspace_files(str(view["id"]))["early.txt"] == b"x"


async def test_a_put_on_an_asleep_compute_writes_a_wake_and_waits_for_it(world: SessionWorld) -> None:
    session_id = await world.opened()
    await world.released(session_id)
    await _past(session_id, "UPDATE sessions SET opened_at = now() - interval '1 day' WHERE id = %s")
    record = await read_record(session_id)
    assert record is not None
    await walk_session(record, datetime.now(UTC))
    await world.until_event(session_id, "session.asleep")
    await world.released(session_id)
    await put_session_file(session_id, "woken.txt", b"y", directory=False)
    assert [event.event for event in await world.events(session_id)].count("session.woke") == 1
    assert await get_session_file(session_id, "woken.txt", directory=False) == b"y"


async def test_a_get_at_the_idle_boundary_is_never_slept_under_by_a_sleep_taken_after_its_compute_read(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = await world.opened()
    await world.released(session_id)
    await _past(session_id, "UPDATE sessions SET opened_at = now() - interval '1 day' WHERE id = %s")
    # The walk read the record idle before the get: its sleep is taken while the route reads the compute.
    idle = await read_record(session_id)
    assert idle is not None
    compute_state = session_files.compute_state

    async def a_sleep_taken_at_the_compute_read(sandbox_session_id: str | None) -> ComputeState:
        state = await compute_state(sandbox_session_id)
        await walk_session(idle, datetime.now(UTC))
        await world.released(session_id)
        return state

    monkeypatch.setattr(session_files, "compute_state", a_sleep_taken_at_the_compute_read)
    assert await get_session_file(session_id, "AGENTS.md", directory=False) == b"be brief"
    assert "session.asleep" not in [event.event for event in await world.events(session_id)]
    record = await read_record(session_id)
    assert record is not None
    assert record.last_files_at is not None


async def test_an_expired_session_serves_a_get_and_refuses_a_put(world: SessionWorld) -> None:
    session_id = await world.opened()
    await put_session_file(session_id, "kept.txt", b"k", directory=False)
    await _past(session_id, "UPDATE sessions SET expires_at = now() - interval '1 second' WHERE id = %s")
    with pytest.raises(ConflictError, match=f"^session {session_id} expired at "):
        await put_session_file(session_id, "late.txt", b"l", directory=False)
    assert await get_session_file(session_id, "kept.txt", directory=False) == b"k"


async def test_a_closed_session_refuses_the_door(world: SessionWorld) -> None:
    session_id = await world.opened()
    await close_session(session_id)
    await world.until_event(session_id, "session.closed")
    with pytest.raises(ConflictError, match=f"^session {session_id} is closed$"):
        await get_session_file(session_id, "AGENTS.md", directory=False)


async def test_the_door_reads_the_provider_s_refusals_by_class(world: SessionWorld) -> None:
    session_id = await world.opened()
    with pytest.raises(NotFoundError, match=r"^absent\.txt is not in the workspace$"):
        await get_session_file(session_id, "absent.txt", directory=False)
    with pytest.raises(BadRequestError, match=r"^path leaves the workspace$"):
        await put_session_file(session_id, "../outside.txt", b"o", directory=False)


async def test_a_directory_moves_as_a_tar(world: SessionWorld) -> None:
    session_id = await world.opened()
    await put_session_file(session_id, "skills/a.md", b"a", directory=False)
    tar_stream = await get_session_file(session_id, "skills", directory=True)
    other = await world.opened()
    await put_session_file(other, "skills", tar_stream, directory=True)
    assert await get_session_file(other, "skills/a.md", directory=False) == b"a"
