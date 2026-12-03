"""The files door on a REAL Postgres and Redis: the state decides, the compute is woken by a command, the clock moves.

OPT-IN (the harness in ``conftest.py``).
"""

from __future__ import annotations

import io
import tarfile
from datetime import UTC, datetime
from typing import Any

import pytest

from tai42_skeleton.operations.errors import BadRequestError, ConflictError, NotFoundError
from tai42_skeleton.operations.sessions import close_session, open_session, session_files
from tai42_skeleton.operations.sessions.session_files import (
    WorkspaceRead,
    get_session_file,
    list_session_files,
    put_session_file,
)
from tai42_skeleton.sessions.actor.compute import ComputeState, compute_state
from tai42_skeleton.sessions.reaper import walk_session
from tai42_skeleton.sessions.store import read_record, sessions_transaction

from .conftest import SessionWorld, moment_past, walked

pytestmark = pytest.mark.integration


async def test_a_put_a_get_and_a_listing_on_a_running_compute_move_the_files_clock(world: SessionWorld) -> None:
    session_id = await world.opened()
    before = datetime.now(UTC)
    assert await put_session_file(session_id, "notes.txt", b"hello", directory=False) == {
        "path": "notes.txt",
        "bytes": 5,
    }
    assert await get_session_file(session_id, "notes.txt") == WorkspaceRead(content=b"hello", directory=False)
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


async def test_a_put_waiting_on_an_open_the_deadline_passed_under_is_refused_expired(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    build = world.kind.build

    async def build_past_the_deadline(rt: Any, template: Any, previous: Any) -> None:
        await build(rt, template, previous)
        async with sessions_transaction() as conn:
            await conn.execute(
                "UPDATE sessions SET expires_at = now() - interval '1 second' WHERE agent = %s", (world.agent,)
            )

    monkeypatch.setattr(world.kind, "build", build_past_the_deadline)
    view = await open_session(agent=world.agent)
    with pytest.raises(ConflictError, match=f"^session {view['id']} expired at "):
        await put_session_file(str(view["id"]), "late.txt", b"x", directory=False)
    assert "late.txt" not in world.sandbox.workspace_files(str(view["id"]))


async def test_a_put_on_an_asleep_compute_writes_a_wake_and_waits_for_it(world: SessionWorld) -> None:
    session_id = await world.opened()
    await world.released(session_id)
    await moment_past(session_id, "opened_at")
    await walked(session_id)
    await world.until_event(session_id, "session.asleep")
    await world.released(session_id)
    await put_session_file(session_id, "woken.txt", b"y", directory=False)
    assert (await world.event_names(session_id)).count("session.woke") == 1
    assert await get_session_file(session_id, "woken.txt") == WorkspaceRead(content=b"y", directory=False)


async def test_a_put_on_a_failed_session_wakes_its_compute_and_the_compute_stays_up(world: SessionWorld) -> None:
    session_id = await world.opened()
    world.kind.start_raises = "engine down"
    await world.send(session_id, "hi")
    await world.until_event(session_id, "session.failed")
    await world.until_destroyed(session_id)
    await world.released(session_id)
    await put_session_file(session_id, "woken.txt", b"y", directory=False)
    await world.released(session_id)
    record = await read_record(session_id)
    assert record is not None
    assert (record.state, await compute_state(record.sandbox_session_id)) == ("failed", "running")
    assert world.sandbox.destroyed == [(session_id, False)]
    assert (await world.event_names(session_id)).count("session.woke") == 1
    assert await get_session_file(session_id, "woken.txt") == WorkspaceRead(content=b"y", directory=False)


async def test_a_get_at_the_idle_boundary_is_never_slept_under_by_a_sleep_taken_after_its_compute_read(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = await world.opened()
    await world.released(session_id)
    await moment_past(session_id, "opened_at")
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
    assert await get_session_file(session_id, "AGENTS.md") == WorkspaceRead(content=b"be brief", directory=False)
    assert "session.asleep" not in await world.event_names(session_id)
    record = await read_record(session_id)
    assert record is not None
    assert record.last_files_at is not None


async def test_an_expired_session_serves_a_get_and_refuses_a_put(world: SessionWorld) -> None:
    session_id = await world.opened()
    await put_session_file(session_id, "kept.txt", b"k", directory=False)
    await moment_past(session_id, "expires_at")
    with pytest.raises(ConflictError, match=f"^session {session_id} expired at "):
        await put_session_file(session_id, "late.txt", b"l", directory=False)
    assert await get_session_file(session_id, "kept.txt") == WorkspaceRead(content=b"k", directory=False)


async def test_a_closed_session_refuses_the_door(world: SessionWorld) -> None:
    session_id = await world.opened()
    await close_session(session_id)
    await world.until_event(session_id, "session.closed")
    with pytest.raises(ConflictError, match=f"^session {session_id} is closed$"):
        await get_session_file(session_id, "AGENTS.md")


async def test_the_door_reads_the_provider_s_refusals_by_class(world: SessionWorld) -> None:
    session_id = await world.opened()
    with pytest.raises(NotFoundError, match=r"^absent\.txt is not in the workspace$"):
        await get_session_file(session_id, "absent.txt")
    await put_session_file(session_id, "afile", b"x", directory=False)
    with pytest.raises(NotFoundError, match=r"^afile/inner\.txt is not in the workspace$"):
        await get_session_file(session_id, "afile/inner.txt")
    with pytest.raises(BadRequestError, match=r"^path leaves the workspace$"):
        await put_session_file(session_id, "../outside.txt", b"o", directory=False)


async def test_a_directory_moves_as_a_tar(world: SessionWorld) -> None:
    session_id = await world.opened()
    await put_session_file(session_id, "skills/a.md", b"a", directory=False)
    skills = await get_session_file(session_id, "skills")
    assert skills.directory
    tar_stream = skills.content
    other = await world.opened()
    await put_session_file(other, "skills", tar_stream, directory=True)
    assert await get_session_file(other, "skills/a.md") == WorkspaceRead(content=b"a", directory=False)


async def test_a_get_of_a_directory_with_no_accept_answers_its_tar(world: SessionWorld) -> None:
    from tai42_skeleton.routers import sessions as router

    from ..routers.interactions._harness import make_request

    session_id = await world.opened()
    await put_session_file(session_id, "skills/a.md", b"a", directory=False)
    params = {"session_id": session_id, "path": "skills"}
    response = await router.get_session_file(make_request("GET", path_params=params))
    assert (response.status_code, response.media_type) == (200, "application/x-tar")
    with tarfile.open(fileobj=io.BytesIO(bytes(response.body))) as archive:
        member = archive.extractfile("a.md")
        assert member is not None
        assert member.read() == b"a"
    file_response = await router.get_session_file(make_request("GET", path_params={**params, "path": "skills/a.md"}))
    assert (bytes(file_response.body), file_response.media_type) == (b"a", "application/octet-stream")
