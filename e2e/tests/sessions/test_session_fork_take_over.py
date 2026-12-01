"""A fork whose source's holder was lost, or stopped by its fence, mid-open, finished by the source's next holder once
the lease lapses; a fork whose engine fails through the kind at its start; and the new session after the fork's end.

The fake kind ends its worker inside ``kind.fork`` — before it acts, or after it acted — or once its ``rt.fail``
returned, once per session, and records each ``kind.fork`` it ran in the new session's workspace; it can hold the
first ``kind.fork`` until the test releases it (``tai42_e2e.session_holds``). The next holder of the source runs the
fork's open on from the new record's facts: ``kind.fork`` once more, then ``session.opened`` on the new session and
``session.forked`` on the source in one write, never one without the other. An input written on the new session while
it opens is queued, its writer taking no hold, and runs once it opened. A failure of the fork's engine start through
the kind is one write on both sessions; the new session is then ``failed`` and free, woken by its next input. The
worker is respawned on the take-over stack, whose leases lapse within seconds; a replica stalled past its lease is
frozen and thawed.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.seeding import seed_editor_principal
from tai42_e2e.session_driving import (
    FIRST_REPLICA,
    TAKE_OVER_DEADLINE,
    close,
    event,
    events,
    final_text,
    lose_the_holder,
    opened,
    person,
    respawn_after_the_engine_ended_it,
    state,
    template,
)
from tai42_e2e.session_holds import held_call_script, release_held_call, wait_for_held_call
from tai42_e2e.stack import TaiStack
from tai42_e2e.waiting import wait_for_async
from tai42_e2e_kinds.engine_state import ATTACHED_FILE, ENGINE_ACTS_FILE

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:e2e-fake-kind")


async def _forks_run(api: ApiClient, session_id: str) -> int:
    """How many ``kind.fork`` calls ran to their act in the session's workspace."""
    acts = await api.request_raw("GET", f"/api/sessions/{session_id}/files/{ENGINE_ACTS_FILE}")
    return acts.content.decode().split().count("fork")


async def _forked_after_a_lost_holder(
    stack: TaiStack, uniq: Callable[[str], str], lose_at: str
) -> tuple[ApiClient, str, str]:
    """A source run for one turn, forked at it, the worker lost at ``lose_at`` and respawned; both ids once the
    fork's open was finished."""
    api = person(stack, uniq)
    source = await opened(
        api, await template(api, uniq, kind_settings={"record_engine_acts": True, "lose_worker_at": lose_at})
    )
    await api.post(f"/api/sessions/{source}/input", json={"text": "hello"})
    await state(api, source, "idle")
    forked = (await api.post(f"/api/sessions/{source}/fork", json={"turn": 1}))["id"]
    respawn_after_the_engine_ended_it(stack)
    await event(api, forked, "session.opened", deadline=TAKE_OVER_DEADLINE)
    marked = await event(api, source, "session.forked")
    assert marked["data"] == {"session": forked, "turn": 1}
    return api, source, forked


async def _opened_once_and_runs(api: ApiClient, source: str, forked: str) -> None:
    """One ``session.opened`` on the fork and one ``session.forked`` on its source, no failure; both run an input."""
    forked_names = [frame["event"] for frame in await events(api, forked)]
    assert (forked_names.count("session.opened"), "session.failed" in forked_names) == (1, False)
    source_names = [frame["event"] for frame in await events(api, source)]
    assert (source_names.count("session.forked"), "error" in source_names) == (1, False)
    detail = await state(api, forked, "idle")
    assert detail["forked_from"] == {"session": source, "turn": 1}
    at = await api.request_raw("GET", f"/api/sessions/{forked}/files/.forked-at")
    assert at.content == b"1"
    for session_id in (forked, source):
        turns = [frame["event"] for frame in await events(api, session_id)].count("turn.started")
        await api.post(f"/api/sessions/{session_id}/input", json={"text": "after"})
        started = await event(api, session_id, "turn.started", count=turns + 1)
        await event(api, session_id, "turn.ended", count=turns + 1)
        assert await final_text(api, session_id, started["turn"]) == "echo: after"


async def test_a_fork_whose_holder_was_lost_before_kind_fork_acted_is_finished_by_the_source_s_next_holder(
    sessions_takeover_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, source, forked = await _forked_after_a_lost_holder(sessions_takeover_stack, uniq, "fork")
    assert await _forks_run(api, forked) == 1
    await _opened_once_and_runs(api, source, forked)
    await close(api, forked)
    await close(api, source)


async def test_a_fork_whose_holder_was_lost_after_kind_fork_acted_runs_it_once_more_and_ends_in_one_write(
    sessions_takeover_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, source, forked = await _forked_after_a_lost_holder(sessions_takeover_stack, uniq, "forked")
    assert await _forks_run(api, forked) == 2
    await _opened_once_and_runs(api, source, forked)
    await close(api, forked)
    await close(api, source)


#: The kind's failure of the fork's engine start through ``rt.fail``: its code and its text.
START_REFUSED = {"code": "engine_refused", "message": "the engine refused to start"}


def _failing_fork_start(**script: Any) -> dict[str, Any]:
    """A script whose engine starts at the source's open and fails through the kind at the fork's start, the call
    counted on from the source's in the workspace the fork copies."""
    return {
        "fail_at": "start",
        "fail_calls": [2],
        "fail_code": START_REFUSED["code"],
        "fail_text": START_REFUSED["message"],
        **script,
    }


async def _runs_an_input(api: ApiClient, session_id: str, text: str) -> None:
    turns = [frame["event"] for frame in await events(api, session_id)].count("turn.started")
    await api.post(f"/api/sessions/{session_id}/input", json={"text": text})
    started = await event(api, session_id, "turn.started", count=turns + 1, deadline=TAKE_OVER_DEADLINE)
    await event(api, session_id, "turn.ended", count=turns + 1, deadline=TAKE_OVER_DEADLINE)
    assert await final_text(api, session_id, started["turn"]) == f"echo: {text}"


async def _failed_in_one_write(api: ApiClient, source: str, forked: str) -> None:
    """The new session ``failed`` with the kind's code and the source's ``error`` the same, neither end written."""
    failed = await event(api, forked, "session.failed", deadline=TAKE_OVER_DEADLINE)
    refused = await event(api, source, "error", deadline=TAKE_OVER_DEADLINE)
    assert failed["data"] == refused["data"] == START_REFUSED
    forked_names = [frame["event"] for frame in await events(api, forked)]
    assert (forked_names.count("session.failed"), "session.opened" in forked_names) == (1, False)
    assert "session.forked" not in [frame["event"] for frame in await events(api, source)]
    detail = await state(api, forked, "failed")
    assert detail["compute"] == "none"


async def test_a_keep_running_fork_whose_start_fails_through_the_kind_ends_in_one_write_and_wakes_on_an_input(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    source = await opened(api, await template(api, uniq, keep_running=True, kind_settings=_failing_fork_start()))
    forked = (await api.post(f"/api/sessions/{source}/fork", json={}))["id"]
    await _failed_in_one_write(api, source, forked)

    await _runs_an_input(api, forked, "after the failure")
    names = [frame["event"] for frame in await events(api, forked)]
    assert names.count("session.woke") == 1
    assert names.index("session.failed") < names.index("session.woke") < names.index("turn.started")
    await close(api, forked)
    await close(api, source)


async def test_a_fork_whose_holder_was_lost_right_after_its_failure_write_leaves_the_new_session_free(
    sessions_takeover_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_takeover_stack, uniq)
    script = _failing_fork_start(lose_worker_at="failed")
    source = await opened(api, await template(api, uniq, keep_running=True, kind_settings=script))
    forked = (await api.post(f"/api/sessions/{source}/fork", json={}))["id"]
    respawn_after_the_engine_ended_it(sessions_takeover_stack)
    await _failed_in_one_write(api, source, forked)

    await _runs_an_input(api, forked, "on the failed fork")
    await _runs_an_input(api, source, "on the source")
    await close(api, forked)
    await close(api, source)


async def test_an_input_written_on_a_fork_while_it_opens_is_queued_and_run_once_it_opened(
    sessions_stack: TaiStack, uniq: Callable[[str], str], tmp_path: Path
) -> None:
    api = person(sessions_stack, uniq)
    source = await opened(api, await template(api, uniq, kind_settings=held_call_script(tmp_path, "fork")))
    forked = (await api.post(f"/api/sessions/{source}/fork", json={}))["id"]
    wait_for_held_call(tmp_path, "fork")
    queued = await api.post(f"/api/sessions/{forked}/input", json={"text": "while it opens"})
    assert queued["turn"] is None
    release_held_call(tmp_path)

    started = await event(api, forked, "turn.started")
    await event(api, forked, "turn.ended")
    assert await final_text(api, forked, started["turn"]) == "echo: while it opens"
    names = [frame["event"] for frame in await events(api, forked)]
    assert names.index("session.opened") < names.index("turn.started")
    await close(api, forked)
    await close(api, source)


async def test_an_input_written_on_a_fork_after_its_holder_was_lost_is_queued_and_run_once_it_opened(
    sessions_takeover_stack: TaiStack, uniq: Callable[[str], str], tmp_path: Path
) -> None:
    api = person(sessions_takeover_stack, uniq)
    script = held_call_script(tmp_path, "fork", lose_worker_at="fork")
    source = await opened(api, await template(api, uniq, kind_settings=script))
    forked = (await api.post(f"/api/sessions/{source}/fork", json={}))["id"]
    respawn_after_the_engine_ended_it(sessions_takeover_stack)
    # The source's next holder runs the fork's open on and is held in its kind.fork.
    wait_for_held_call(tmp_path, "fork")
    queued = await api.post(f"/api/sessions/{forked}/input", json={"text": "after the loss"})
    assert queued["turn"] is None
    release_held_call(tmp_path)

    started = await event(api, forked, "turn.started", deadline=TAKE_OVER_DEADLINE)
    await event(api, forked, "turn.ended")
    assert await final_text(api, forked, started["turn"]) == "echo: after the loss"
    names = [frame["event"] for frame in await events(api, forked)]
    assert (names.count("session.opened"), names.index("session.opened") < names.index("turn.started")) == (1, True)
    await close(api, forked)
    await close(api, source)


async def test_a_fork_whose_holder_was_lost_right_after_its_end_is_taken_as_any_session(
    sessions_takeover_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_takeover_stack, uniq)
    source = await opened(api, await template(api, uniq, keep_running=True))
    forked = (await api.post(f"/api/sessions/{source}/fork", json={}))["id"]
    await event(api, forked, "session.opened")
    await event(api, source, "session.forked")
    lose_the_holder(sessions_takeover_stack)

    async def reattached() -> bool:
        attached = await api.request_raw("GET", f"/api/sessions/{forked}/files/{ATTACHED_FILE}")
        return attached.status_code == 200

    # The walk takes the new session's lapsed lease and reattaches its engine.
    await wait_for_async(reattached, deadline=TAKE_OVER_DEADLINE, message="the fork's engine was never reattached")
    await _runs_an_input(api, source, "on the source")
    await _runs_an_input(api, forked, "on the fork")
    assert [frame["event"] for frame in await events(api, forked)].count("session.opened") == 1
    await close(api, forked)
    await close(api, source)


@pytest.mark.needs("topology:replicas", "process:freeze")
async def test_a_source_holder_stopped_by_its_fence_writes_nothing_more_on_the_fork(
    sessions_takeover_stack: TaiStack, uniq: Callable[[str], str], tmp_path: Path
) -> None:
    stack = sessions_takeover_stack
    owner = uniq("session-owner").replace("_", "-")
    key = seed_editor_principal(stack.infra, stack.resources, owner_id=owner, key_id=f"{owner}-key")
    holding = key.api(stack.base_url(stack.port_a))
    other = key.api(stack.base_url(stack.port_b))
    script = held_call_script(tmp_path, "fork", record_engine_acts=True)
    source = await opened(holding, await template(holding, uniq, kind_settings=script))
    forked = (await holding.post(f"/api/sessions/{source}/fork", json={}))["id"]
    wait_for_held_call(tmp_path, "fork")
    # The source's holder stalls inside kind.fork past its lease; the other replica's walk runs the fork on.
    stack.freeze(FIRST_REPLICA)
    try:
        await event(other, forked, "session.opened", deadline=TAKE_OVER_DEADLINE)
        await event(other, source, "session.forked")
    finally:
        stack.thaw(FIRST_REPLICA)
    release_held_call(tmp_path)

    async def stalled_fork_ran() -> bool:
        return await _forks_run(other, forked) == 2

    # The stalled holder's kind.fork goes on once released; its next write meets the fence and it stops.
    await wait_for_async(stalled_fork_ran, deadline=30.0, message="the stalled holder's kind.fork never went on")
    await _runs_an_input(other, forked, "on the fork")
    await _runs_an_input(other, source, "on the source")
    forked_names = [frame["event"] for frame in await events(other, forked)]
    assert (forked_names.count("session.opened"), "session.failed" in forked_names) == (1, False)
    source_names = [frame["event"] for frame in await events(other, source)]
    assert (source_names.count("session.forked"), "error" in source_names) == (1, False)
    await close(other, forked)
    await close(other, source)
