"""The files door on a compute that is not up: acts that arrive together wake it once, and each is served after that
wake — a put on an ``opening`` session once it opened, a put on a compute a wake is creating once that wake landed, a
get beside a version move once the move's ``session.woke`` was written, and never on a ``session.woke`` from before the
act —; a ``keep_running`` session's wake brings its engine up under the holder. A transfer longer than the idle limit,
or starting right after its wake, is never slept under: it renews the session's files clock while it runs.

Most sets run on the clock stack, where an idle session sleeps within seconds of its last act. The fake provider holds
a create until the test releases it (``tai42_e2e.session_holds``), so an act is written while the compute is coming
up, the act's ``wake`` read from the stack's store.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime
from typing import Any

import pytest

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.manifests.sessions import SESSIONS_CLOCK_IDLE_SECONDS
from tai42_e2e.session_files import engine_acts, file_put, session_file
from tai42_e2e.session_holds import held_create_image, release_held_act, wait_for_held_act
from tai42_e2e.session_log import event, event_names, final_text, logged_until
from tai42_e2e.session_rows import session_compute
from tai42_e2e.session_setup import close, opened, person, switch_image, template
from tai42_e2e.session_store import wakes_written, written_commands
from tai42_e2e.stack import TaiStack
from tai42_e2e.waiting import wait_for_async
from tai42_e2e_fixtures.sandbox_switches import HELD_TRANSFER_FILE, HELD_TRANSFER_SECONDS
from tai42_e2e_kinds.names import FAKE_KIND

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:e2e-fake-kind")

#: How long the walk's sleep of an idle session is waited for.
SLEEP_DEADLINE = SESSIONS_CLOCK_IDLE_SECONDS + 15.0


async def test_a_put_and_an_input_arriving_together_on_a_sleeping_compute_wake_it_once(
    sessions_clock_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_clock_stack, uniq)
    session_id = await opened(api, await template(api, uniq))
    await event(api, session_id, "session.asleep", deadline=SLEEP_DEADLINE)
    put, sent = await asyncio.gather(
        api.request_raw("PUT", f"/api/sessions/{session_id}/files/together.txt", content=b"together"),
        api.post(f"/api/sessions/{session_id}/input", json={"text": "together"}),
    )
    assert put.status_code == 200
    assert put.json()["data"] == {"path": "together.txt", "bytes": 8}
    assert sent["input_id"]
    await event(api, session_id, "turn.ended")
    assert await final_text(api, session_id, 1) == "echo: together"
    names = await event_names(api, session_id)
    assert names.count("session.woke") == 1
    assert names.index("session.asleep") < names.index("session.woke") < names.index("turn.started")
    await close(api, session_id)


async def test_two_puts_on_a_sleeping_compute_are_both_served_after_one_wake(
    sessions_clock_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_clock_stack, uniq)
    session_id = await opened(api, await template(api, uniq))
    await event(api, session_id, "session.asleep", deadline=SLEEP_DEADLINE)
    puts = await asyncio.gather(
        *(
            api.request_raw("PUT", f"/api/sessions/{session_id}/files/{name}.txt", content=name.encode())
            for name in ("first", "second")
        )
    )
    assert [put.status_code for put in puts] == [200, 200]
    names = await event_names(api, session_id)
    assert names.count("session.woke") == 1
    for name in ("first", "second"):
        assert await session_file(api, session_id, f"{name}.txt") == name.encode()
    await close(api, session_id)


async def test_a_files_act_waking_a_keep_running_session_starts_its_engine_under_the_holder(
    sessions_clock_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_clock_stack, uniq)
    agent = await template(api, uniq, keep_running=True, kind_settings={"record_engine_acts": True})
    session_id = await opened(api, agent)
    await event(api, session_id, "session.asleep", deadline=SLEEP_DEADLINE)
    await file_put(api, session_id, "woken.txt", b"woken")

    async def started_again() -> list[str] | None:
        lines = await engine_acts(api, session_id)
        return lines if lines.count("start") >= 2 else None

    acts = await wait_for_async(started_again, deadline=30.0, message="the woken engine never started")
    assert acts[:3] == ["start", "shutdown", "start"]
    names = await event_names(api, session_id)
    assert names.count("session.woke") == 1
    assert "session.failed" not in names
    await close(api, session_id)


async def test_a_transfer_longer_than_the_idle_limit_is_never_slept_under(
    sessions_clock_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    assert HELD_TRANSFER_SECONDS > 2 * SESSIONS_CLOCK_IDLE_SECONDS
    api = person(sessions_clock_stack, uniq)
    image = switch_image(uniq, "get-held")
    session_id = await opened(api, await template(api, uniq, kind_settings={"image": image}))
    await file_put(api, session_id, HELD_TRANSFER_FILE, b"held")

    assert await session_file(api, session_id, HELD_TRANSFER_FILE) == b"held"
    assert await session_compute(api, session_id) == "running"
    # The compute the read was served from stayed up through it: the first sleep comes after the read, never a wake
    # before it.
    logged = await logged_until(
        api, session_id, _to_the_first_sleep, deadline=SLEEP_DEADLINE, message=f"{session_id} never slept"
    )
    assert [frame["event"] for frame in logged].count("session.woke") == 0
    assert _seconds_between(_first(logged, "session.opened"), logged[-1]) >= HELD_TRANSFER_SECONDS
    await close(api, session_id)


def _to_the_first_sleep(logged: list[dict[str, Any]]) -> list[dict[str, Any]] | None:
    """The log up to its first ``session.asleep``, once it holds one."""
    return list(logged) if logged[-1]["event"] == "session.asleep" else None


def _first(logged: list[dict[str, Any]], name: str) -> dict[str, Any]:
    return next(frame for frame in logged if frame["event"] == name)


def _seconds_between(earlier: dict[str, Any], later: dict[str, Any]) -> float:
    """The seconds between two logged events, by the times the log wrote them at."""
    return (datetime.fromisoformat(later["at"]) - datetime.fromisoformat(earlier["at"])).total_seconds()


def _put(api: ApiClient, session_id: str, name: str, data: bytes) -> asyncio.Future[Any]:
    return asyncio.ensure_future(api.request_raw("PUT", f"/api/sessions/{session_id}/files/{name}", content=data))


@pytest.mark.needs("files", "store:postgres")
async def test_a_put_on_an_opening_session_before_its_create_lands_after_session_opened(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    image, tag = held_create_image(uniq, after=0)
    agent = await template(api, uniq, kind_settings={"image": image})
    session_id = (await api.post("/api/sessions", json={"agent": agent}))["id"]
    wait_for_held_act(sessions_stack, tag)
    detail = await api.get(f"/api/sessions/{session_id}")
    assert (detail["state"], detail["sandbox_session_id"]) == ("opening", None)
    putting = _put(api, session_id, "early.txt", b"early")
    assert not putting.done()
    release_held_act(sessions_stack, tag)

    put = await putting
    assert put.status_code == 200, put.text
    names = await event_names(api, session_id)
    assert ("session.opened" in names, "session.woke" in names) == (True, False)
    assert "wake" not in written_commands(sessions_stack, session_id)
    assert await session_file(api, session_id, "early.txt") == b"early"
    await close(api, session_id)


@pytest.mark.needs("files", "store:postgres")
async def test_a_put_on_a_compute_a_wake_is_creating_is_served_when_that_wake_lands(
    sessions_clock_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_clock_stack, uniq)
    image, tag = held_create_image(uniq, after=1)
    session_id = await opened(api, await template(api, uniq, kind_settings={"image": image}))
    await event(api, session_id, "session.asleep", deadline=SLEEP_DEADLINE)
    # The input route waits on the holder for its answer, so it is sent beside the hold and read after it.
    sending = asyncio.ensure_future(api.post(f"/api/sessions/{session_id}/input", json={"text": "waking"}))
    await asyncio.to_thread(wait_for_held_act, sessions_clock_stack, tag)
    putting = _put(api, session_id, "creating.txt", b"creating")
    await wakes_written(sessions_clock_stack, session_id, 1)
    assert not putting.done()
    release_held_act(sessions_clock_stack, tag)

    put = await putting
    assert put.status_code == 200, put.text
    assert (await sending)["input_id"]
    await event(api, session_id, "turn.ended")
    names = await event_names(api, session_id)
    assert names.count("session.woke") == 1
    assert await session_file(api, session_id, "creating.txt") == b"creating"
    await close(api, session_id)


@pytest.mark.needs("files")
async def test_a_put_on_a_session_woken_and_slept_before_is_not_served_on_the_old_wake(
    sessions_clock_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_clock_stack, uniq)
    image, tag = held_create_image(uniq, after=2)
    session_id = await opened(api, await template(api, uniq, kind_settings={"image": image}))
    await event(api, session_id, "session.asleep", deadline=SLEEP_DEADLINE)
    first = await _put(api, session_id, "first.txt", b"first")
    assert first.status_code == 200, first.text
    await event(api, session_id, "session.asleep", count=2, deadline=SLEEP_DEADLINE)
    putting = _put(api, session_id, "second.txt", b"second")
    await asyncio.to_thread(wait_for_held_act, sessions_clock_stack, tag)
    # The second put's wake is held at its create: the woke before it does not serve it.
    assert not putting.done()
    release_held_act(sessions_clock_stack, tag)

    second = await putting
    assert second.status_code == 200, second.text
    names = await event_names(api, session_id)
    assert names.count("session.woke") == 2
    assert await session_file(api, session_id, "second.txt") == b"second"
    await close(api, session_id)


async def test_a_transfer_starting_right_after_its_wake_is_never_slept_under(
    sessions_clock_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    assert HELD_TRANSFER_SECONDS > 2 * SESSIONS_CLOCK_IDLE_SECONDS
    api = person(sessions_clock_stack, uniq)
    image = switch_image(uniq, "get-held")
    session_id = await opened(api, await template(api, uniq, kind_settings={"image": image}))
    await file_put(api, session_id, HELD_TRANSFER_FILE, b"held")
    await event(api, session_id, "session.asleep", deadline=SLEEP_DEADLINE)

    assert await session_file(api, session_id, HELD_TRANSFER_FILE) == b"held"
    assert await session_compute(api, session_id) == "running"

    # The wake and the transfer behind it: one woke, and the next sleep no sooner than the transfer's length after it.
    def to_the_sleep_after_the_wake(logged: list[dict[str, Any]]) -> list[dict[str, Any]] | None:
        names = [frame["event"] for frame in logged]
        return list(logged) if "session.woke" in names and names[-1] == "session.asleep" else None

    logged = await logged_until(
        api,
        session_id,
        to_the_sleep_after_the_wake,
        deadline=SLEEP_DEADLINE,
        message=f"{session_id} never slept after its wake",
    )
    assert [frame["event"] for frame in logged].count("session.woke") == 1
    assert _seconds_between(_first(logged, "session.woke"), logged[-1]) >= HELD_TRANSFER_SECONDS
    await close(api, session_id)


@pytest.mark.needs("files", "store:postgres")
async def test_a_get_beside_a_version_move_is_served_after_the_move_s_wake(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    agent = await template(api, uniq)
    session_id = await opened(api, agent)
    await file_put(api, session_id, "kept.txt", b"kept")
    image, tag = held_create_image(uniq, after=0)
    await api.post(
        f"/api/agents/{agent}/versions",
        json={"kind": FAKE_KIND, "instructions": "v2", "kind_settings": {"image": image}},
    )
    await api.post(f"/api/sessions/{session_id}/agent-version", json={})
    wait_for_held_act(sessions_stack, tag)
    getting = asyncio.ensure_future(api.request_raw("GET", f"/api/sessions/{session_id}/files/kept.txt"))
    await wakes_written(sessions_stack, session_id, 1)
    assert not getting.done()
    release_held_act(sessions_stack, tag)

    got = await getting
    assert (got.status_code, got.content) == (200, b"kept")
    await event(api, session_id, "session.agent_version")
    names = await event_names(api, session_id)
    assert names.count("session.woke") == 1
    commands = written_commands(sessions_stack, session_id)
    assert commands.index("agent_version") < commands.index("wake"), commands
    await close(api, session_id)
