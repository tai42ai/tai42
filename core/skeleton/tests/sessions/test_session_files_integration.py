"""The files door on a REAL Postgres and Redis: the state decides, the compute is woken by a command, the clock
moves.
"""

from __future__ import annotations

import asyncio
import io
import re
import tarfile
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import pytest
from tai42_contract.errors import UnavailableError
from tai42_contract.sandbox import SandboxError
from tai42_kit.sandbox.session import PathEntry
from tai42_kit.time_testing import park_until

from tai42_skeleton.db.transactions import skeleton_transaction
from tai42_skeleton.operations.errors import BadRequestError, ConflictError, NotFoundError, NotSupportedError
from tai42_skeleton.operations.sessions import close_session, open_session, session_files
from tai42_skeleton.operations.sessions.session_files import (
    WorkspaceRead,
    get_session_file,
    list_session_files,
    put_session_file,
)
from tai42_skeleton.sessions.actor.compute import ComputeState, compute_state
from tai42_skeleton.sessions.log import LoggedEvent
from tai42_skeleton.sessions.reaper import walk_session
from tai42_skeleton.sessions.store import read_record

from ..sandbox.in_memory_provider import InMemorySession
from .conftest import PreparingSandbox, SessionWorld, TarringSession, moment_past, walked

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
        async with skeleton_transaction() as conn:
            await conn.execute(
                "UPDATE sessions SET expires_at = now() - interval '1 second' WHERE agent = %s", (world.agent,)
            )

    monkeypatch.setattr(world.kind, "build", build_past_the_deadline)
    view = await open_session(agent=world.agent)
    with pytest.raises(ConflictError, match=f"^session {view['id']} expired at "):
        await put_session_file(str(view["id"]), "late.txt", b"x", directory=False)
    assert "late.txt" not in world.sandbox.workspace_files(str(view["id"]))


def _engine_hosts_refused(world: SessionWorld, monkeypatch: pytest.MonkeyPatch, released: asyncio.Event) -> str:
    """The holder's engine-hosts read raises once ``released``; the prepare before it waits for ``released``."""
    prepare = world.sandbox.prepare_environment

    async def prepared_once_released(environment: Any) -> Any:
        await park_until(released)
        return await prepare(environment)

    def hosts() -> list[str]:
        if released.is_set():
            raise RuntimeError("no hosts")
        return []

    monkeypatch.setattr(world.sandbox, "prepare_environment", prepared_once_released)
    monkeypatch.setattr(world.kind, "engine_hosts", hosts)
    return f"agent kind {world.kind.name} declares no valid engine hosts: no hosts"


def _build_raises(world: SessionWorld, monkeypatch: pytest.MonkeyPatch, released: asyncio.Event) -> str:
    async def build_raising_once_released(rt: Any, template: Any, previous: Any) -> None:
        await park_until(released)
        raise RuntimeError("no disk")

    monkeypatch.setattr(world.kind, "build", build_raising_once_released)
    return "no disk"


def _start_raises(world: SessionWorld, monkeypatch: pytest.MonkeyPatch, released: asyncio.Event) -> str:
    world.kind.hold_start = released
    world.kind.start_raises = "the engine would not start"
    return "the engine would not start"


def _start_fails_through_the_kind(world: SessionWorld, monkeypatch: pytest.MonkeyPatch, released: asyncio.Event) -> str:
    world.kind.hold_start = released
    world.kind.start_fails = ("engine_refused", "the engine refused to start")
    return "the engine refused to start"


@pytest.mark.parametrize(
    "failing_step", [_engine_hosts_refused, _build_raises, _start_raises, _start_fails_through_the_kind]
)
async def test_a_put_waiting_on_an_open_that_fails_is_refused_failed_to_open(
    world: SessionWorld,
    monkeypatch: pytest.MonkeyPatch,
    failing_step: Callable[[SessionWorld, pytest.MonkeyPatch, asyncio.Event], str],
) -> None:
    # The open's failing step waits until the put is waiting on the log for the open's end.
    released = asyncio.Event()
    message = failing_step(world, monkeypatch, released)
    first_event_after = session_files.first_event_after

    async def waited_once_seen(session_id: str, after: int, ends: Callable[[LoggedEvent], bool]) -> LoggedEvent:
        released.set()
        return await first_event_after(session_id, after, ends)

    monkeypatch.setattr(session_files, "first_event_after", waited_once_seen)
    view = await open_session(agent=world.agent, keep_running=True)
    with pytest.raises(ConflictError, match=f"^session {view['id']} failed to open: {re.escape(message)}$"):
        await put_session_file(str(view["id"]), "x.txt", b"x", directory=False)
    assert "x.txt" not in world.sandbox.workspace_files(str(view["id"]))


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
    assert (world.sandbox.destroyed, world.sandbox.removed) == ([session_id], [])
    assert (await world.event_names(session_id)).count("session.woke") == 1
    assert await get_session_file(session_id, "woken.txt") == WorkspaceRead(content=b"y", directory=False)


async def test_the_files_of_a_failed_keep_running_session_are_served_on_its_woken_compute_and_no_engine_starts(
    world: SessionWorld,
) -> None:
    session_id = await world.kept_running_then_failed()
    starts = world.kind.calls.count("start")
    await put_session_file(session_id, "woken.txt", b"y", directory=False)
    assert await get_session_file(session_id, "woken.txt") == WorkspaceRead(content=b"y", directory=False)
    await world.released(session_id)
    record = await read_record(session_id)
    assert record is not None
    assert (record.state, await compute_state(record.sandbox_session_id)) == ("failed", "running")
    assert world.kind.calls.count("start") == starts
    assert world.sandbox.destroyed == [session_id]
    names = await world.event_names(session_id)
    assert (names.count("session.woke"), names.count("session.failed")) == (1, 1)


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


async def test_the_door_answers_every_other_refusal_by_its_kind_with_its_own_text(world: SessionWorld) -> None:
    session_id = await world.opened()
    await put_session_file(session_id, "skills/a.md", b"a", directory=False)
    await put_session_file(session_id, "afile", b"x", directory=False)
    with pytest.raises(BadRequestError, match=r"^path 'skills' is a directory$"):
        await put_session_file(session_id, "skills", b"bytes", directory=False)
    with pytest.raises(ConflictError, match=r"^path 'afile/inner\.txt' lies under a file$"):
        await put_session_file(session_id, "afile/inner.txt", b"i", directory=False)
    with pytest.raises(ConflictError, match=r"^path 'afile' is not a directory$"):
        await list_session_files(session_id, "afile")
    for body in (b"hello", b""):
        with pytest.raises(BadRequestError, match=r"^the directory transfer is not a tar stream: "):
            await put_session_file(session_id, "skills", body, directory=True)


async def test_the_door_refuses_a_file_verb_at_another_kind_than_a_regular_file(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    answered = TarringSession._stat

    async def a_pipe(self: TarringSession, path: str) -> PathEntry | None:
        return PathEntry("other", None) if path.endswith("/pipe") else await answered(self, path)

    monkeypatch.setattr(TarringSession, "_stat", a_pipe)
    session_id = await world.opened()
    with pytest.raises(ConflictError, match=r"^path 'pipe' is not a regular file$"):
        await get_session_file(session_id, "pipe")
    with pytest.raises(ConflictError, match=r"^path 'pipe' is not a regular file$"):
        await put_session_file(session_id, "pipe", b"p", directory=False)


async def test_the_door_answers_a_directory_verb_the_provider_lacks_as_not_supported(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(PreparingSandbox, "session_cls", InMemorySession)
    session_id = await world.opened()
    await put_session_file(session_id, "skills/a.md", b"a", directory=False)
    with pytest.raises(NotSupportedError, match=r"^get_file\(directory=True\): not supported by "):
        await get_session_file(session_id, "skills")
    with pytest.raises(NotSupportedError, match=r"^list_dir: not supported by "):
        await list_session_files(session_id, "skills")
    with pytest.raises(NotSupportedError, match=r"^put_file\(directory=True\): not supported by "):
        await put_session_file(session_id, "skills", b"tar", directory=True)


async def test_a_failure_of_the_runtime_is_the_interrupted_transfer(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def a_failing_read(self: TarringSession, path: str) -> bytes:
        raise SandboxError("boom")

    monkeypatch.setattr(TarringSession, "_get_file", a_failing_read)
    session_id = await world.opened()
    await put_session_file(session_id, "notes.txt", b"n", directory=False)
    with pytest.raises(UnavailableError, match=r"^the transfer was interrupted: boom$"):
        await get_session_file(session_id, "notes.txt")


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
        member = archive.extractfile("./a.md")
        assert member is not None
        assert member.read() == b"a"
    file_response = await router.get_session_file(make_request("GET", path_params={**params, "path": "skills/a.md"}))
    assert (bytes(file_response.body), file_response.media_type) == (b"a", "application/octet-stream")
