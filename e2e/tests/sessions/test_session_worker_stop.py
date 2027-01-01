"""The worker's stop: each holder told, its hold ended where it reads the queue within ``TAI_SESSIONS_STOP_SECONDS``,
and past the bound its task ended, the session's queue left as it was for the next holder once the lease lapses.

The worker is stopped as a process manager stops it (a SIGTERM) on the take-over stack, whose leases lapse and whose
stop is bounded within seconds; what the stopped holder left is read from the stack's Postgres once its worker ended,
its stop's one line from that worker's log, then the worker is respawned. The fake kind holds its first ``start`` until
the test releases it once the app began its stop (``tai42_e2e.session_holds``), or writes its ``fail`` first and
outlasts the bound; a held turn ended with its hold has the fake kind call ``fail``, ``open_turn`` and ``engine_gone``
and write what each raised to the test's directory, its engine then found ``gone`` by the next holder's ``attach``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from tai42_e2e.holding_worker import (
    TAKE_OVER_DEADLINE,
    begin_the_worker_s_stop,
    holding_process,
    send_abandoned,
    wait_for_the_app_s_stop,
    worker_log_since,
    worker_log_size,
)
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.manifests.sessions import SESSIONS_SHORT_STOP_SECONDS
from tai42_e2e.session_files import attach_acknowledged
from tai42_e2e.session_holds import held_call_script, release_held_call, wait_for_held_call
from tai42_e2e.session_log import event, events, turn_reply
from tai42_e2e.session_setup import close, opened, person, template
from tai42_e2e.session_store import hold_released, pending_commands, stored_events, written_commands
from tai42_e2e.stack import TaiStack
from tai42_e2e_kinds.host_signals import read_after_hold
from tai42_e2e_waiting import wait_for

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:e2e-fake-kind", "store:postgres")

_FAILURE = {"code": "engine_lost", "message": "the engine was lost"}


def _ended_on_its_word(session_id: str) -> str:
    return f"session {session_id}: its worker stops; the hold ends and its lease lapses"


def _ended_past_the_bound(session_id: str) -> str:
    return (
        f"session {session_id}: its holder still held past TAI_SESSIONS_STOP_SECONDS "
        f"({SESSIONS_SHORT_STOP_SECONDS}); its task is ended"
    )


async def _input_held_in_its_start(
    stack: TaiStack, api: ApiClient, session_id: str, signal_dir: Path
) -> asyncio.Future[Any]:
    """The session's input written, its holder held in the fake kind's ``start``; the send, which waits
    with it where the worker it reached holds the session."""
    sending = asyncio.ensure_future(api.post(f"/api/sessions/{session_id}/input", json={"text": "hello"}))
    await asyncio.to_thread(wait_for_held_call, signal_dir, "start")
    assert pending_commands(stack, session_id)[0][0] == "input"
    return sending


async def _runs_its_turn(api: ApiClient, session_id: str) -> list[dict[str, Any]]:
    """The next holder runs the input's turn to its end; the log after it."""
    assert await turn_reply(api, session_id, deadline=TAKE_OVER_DEADLINE) == "echo: hello"
    return await events(api, session_id)


async def test_a_stop_while_the_kind_s_start_runs_ends_the_hold_at_its_return_within_the_bound(
    sessions_takeover_stack: TaiStack, uniq: Callable[[str], str], tmp_path: Path
) -> None:
    stack = sessions_takeover_stack
    api = person(stack, uniq)
    session_id = await opened(api, await template(api, uniq, kind_settings=held_call_script(tmp_path, "start")))
    sending = await _input_held_in_its_start(stack, api, session_id, tmp_path)
    await send_abandoned(sending)
    holder = await holding_process(stack, session_id)
    offset = worker_log_size(stack, holder)
    stopping = begin_the_worker_s_stop(stack, holder)
    await wait_for_the_app_s_stop(stack, holder, offset)
    release_held_call(tmp_path)
    await stopping

    log = worker_log_since(stack, holder, offset)
    assert _ended_on_its_word(session_id) in log
    assert _ended_past_the_bound(session_id) not in log
    names = stored_events(stack, session_id)
    assert not {"turn.started", "input.dropped", "session.failed"} & set(names), names
    assert [kind for kind, _ in pending_commands(stack, session_id)] == ["input"]

    stack.restart(holder)
    assert (await attach_acknowledged(api, session_id))["turn"] is None
    logged = await _runs_its_turn(api, session_id)
    names = [frame["event"] for frame in logged]
    assert (names.count("turn.started"), "session.failed" in names) == (1, False)
    await close(api, session_id)


async def test_a_start_that_outlasts_the_bound_has_its_task_ended_and_its_fail_kept_for_the_next_holder(
    sessions_takeover_stack: TaiStack, uniq: Callable[[str], str], tmp_path: Path
) -> None:
    stack = sessions_takeover_stack
    api = person(stack, uniq)
    script = held_call_script(
        tmp_path,
        "start",
        fail_at="start",
        fail_calls=[1],
        fail_code=_FAILURE["code"],
        fail_text=_FAILURE["message"],
        fail_before_hold=True,
    )
    session_id = await opened(api, await template(api, uniq, kind_settings=script))
    sending = await _input_held_in_its_start(stack, api, session_id, tmp_path)
    await send_abandoned(sending)
    holder = await holding_process(stack, session_id)
    offset = worker_log_size(stack, holder)
    await begin_the_worker_s_stop(stack, holder)

    log = worker_log_since(stack, holder, offset)
    assert _ended_past_the_bound(session_id) in log
    assert _ended_on_its_word(session_id) not in log
    names = stored_events(stack, session_id)
    assert not {"turn.started", "session.failed"} & set(names), names
    pending = pending_commands(stack, session_id)
    assert [kind for kind, _ in pending] == ["input", "fail"]
    assert pending[1][1] == _FAILURE

    stack.restart(holder)
    failed = await event(api, session_id, "session.failed", deadline=TAKE_OVER_DEADLINE)
    assert failed["data"] == _FAILURE
    logged = await _runs_its_turn(api, session_id)
    names = [frame["event"] for frame in logged]
    assert (names.count("session.failed"), names.count("turn.started"), "input.dropped" in names) == (1, 1, False)
    assert names.index("session.failed") < names.index("turn.started")
    await close(api, session_id)


async def test_a_stop_while_a_turn_runs_ends_the_hold_between_its_acts_and_the_next_holder_attaches_to_the_turn(
    sessions_takeover_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = sessions_takeover_stack
    api = person(stack, uniq)
    script = {"hold": True, "attach_state": "mid_turn"}
    session_id = await opened(api, await template(api, uniq, kind_settings=script))
    await hold_released(stack, session_id)
    assert (await api.post(f"/api/sessions/{session_id}/input", json={"text": "long"}))["turn"] == 1
    await event(api, session_id, "turn.started")
    holder = await holding_process(stack, session_id)
    offset = worker_log_size(stack, holder)
    await begin_the_worker_s_stop(stack, holder)

    log = worker_log_since(stack, holder, offset)
    assert _ended_on_its_word(session_id) in log
    assert _ended_past_the_bound(session_id) not in log
    names = stored_events(stack, session_id)
    assert (names.count("turn.started"), "turn.ended" in names) == (1, False)

    stack.restart(holder)
    assert (await attach_acknowledged(api, session_id))["turn"] == {"turn": 1, "frame_id": None}
    assert await api.post(f"/api/sessions/{session_id}/stop", json={}) == {"turn": 1}
    ended = await event(api, session_id, "turn.ended")
    assert ended["data"]["stopped"] is True
    logged = await events(api, session_id)
    names = [frame["event"] for frame in logged]
    assert (names.count("turn.started"), names.count("turn.ended"), names.count("message.final")) == (1, 1, 1)
    assert not [frame for frame in logged if frame["event"] == "error"]
    await close(api, session_id)


async def test_a_fail_an_open_turn_or_an_engine_s_end_the_kind_calls_after_its_hold_ended_raises_and_writes_nothing(
    sessions_takeover_stack: TaiStack, uniq: Callable[[str], str], tmp_path: Path
) -> None:
    stack = sessions_takeover_stack
    api = person(stack, uniq)
    script = {"hold": True, "act_after_hold": True, "signal_dir": str(tmp_path), "attach_state": "gone"}
    session_id = await opened(api, await template(api, uniq, kind_settings=script))
    await hold_released(stack, session_id)
    assert (await api.post(f"/api/sessions/{session_id}/input", json={"text": "long"}))["turn"] == 1
    await event(api, session_id, "turn.started")
    holder = await holding_process(stack, session_id)
    await begin_the_worker_s_stop(stack, holder)

    raised = wait_for(
        lambda: read_after_hold(str(tmp_path)), deadline=30.0, message="the fake kind never acted after its hold"
    )
    assert raised["fail"] == f"the hold on session {session_id} has ended"
    assert raised["open_turn"] == f"the hold on session {session_id} has ended"
    assert raised["engine_gone"] == f"the hold on session {session_id} has ended"
    assert not {"fail", "engine_turn"} & set(written_commands(stack, session_id))
    assert not {"session.failed", "error"} & set(stored_events(stack, session_id))

    stack.restart(holder)
    ended = await event(api, session_id, "turn.ended", deadline=TAKE_OVER_DEADLINE)
    assert (ended["data"]["stopped"], ended["data"]["cause"]) == (True, "worker lost")
    await close(api, session_id)
