"""The kind's failure as a command on the session's queue: written by ``rt.fail`` from wherever the kind calls it,
executed by the holder at the exit of the kind call it was written during, or by the next holder first where the one
that wrote it was lost before.

The fake kind's script fails a step through ``rt.fail`` called from a task of the engine's own, which the step awaits,
and can end its own worker right after that ``fail`` was written; the worker is respawned on the take-over stack,
whose leases lapse within seconds. A task of the engine's own that raises fails the session through ``rt.fail`` with
what it raised.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path

import pytest

from tai42_e2e.holding_worker import TAKE_OVER_DEADLINE, respawn_after_the_engine_ended_it, send_abandoned
from tai42_e2e.session_log import engine_turn_refused, event, event_names, turn_reply
from tai42_e2e.session_rows import state
from tai42_e2e.session_setup import close, opened, person, template
from tai42_e2e.stack import TaiStack
from tai42_e2e_kinds.engine import ENGINE_TASK_FAILED_CODE

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:e2e-fake-kind")

_FAILURE = {"code": "engine_lost", "message": "the engine was lost"}


def _failing_placement(**script: object) -> dict[str, object]:
    """A script whose first placement fails through ``rt.fail`` called from a task of the engine's own."""
    return {
        "fail_at": "place",
        "fail_calls": [1],
        "fail_code": _FAILURE["code"],
        "fail_text": _FAILURE["message"],
        "fail_from_task": True,
        **script,
    }


async def test_a_kind_s_failure_written_from_its_own_task_while_the_placement_runs_drops_the_input_at_its_exit(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    session_id = await opened(api, await template(api, uniq, kind_settings=_failing_placement()))
    sent = await api.post(f"/api/sessions/{session_id}/input", json={"text": "hi"})
    assert sent["turn"] is None
    failed = await event(api, session_id, "session.failed")
    assert failed["data"] == _FAILURE
    dropped = await event(api, session_id, "input.dropped")
    assert (dropped["data"]["input_id"], dropped["data"]["cause"]) == (sent["input_id"], "failed")
    names = await event_names(api, session_id)
    assert (names.count("session.failed"), "turn.started" in names) == (1, False)
    await state(api, session_id, "failed", compute="none")
    await close(api, session_id)


async def test_a_kind_s_failure_written_from_its_own_task_while_the_placement_before_an_engine_turn_runs_refuses_it(
    sessions_stack: TaiStack, uniq: Callable[[str], str], tmp_path: Path
) -> None:
    api = person(sessions_stack, uniq)
    script = _failing_placement(engine_event="noticed", engine_event_at="start", signal_dir=str(tmp_path))
    session_id = await opened(api, await template(api, uniq, keep_running=True, kind_settings=script))

    await engine_turn_refused(api, session_id, f"session failed ({_FAILURE['code']})", tmp_path)
    failed = await event(api, session_id, "session.failed")
    assert failed["data"] == _FAILURE
    names = await event_names(api, session_id)
    assert (names.count("session.failed"), "turn.started" in names) == (1, False)
    await state(api, session_id, "failed", compute="none")
    await close(api, session_id)


async def test_a_kind_s_failure_whose_holder_was_lost_before_executing_it_is_executed_first_by_the_next_holder(
    sessions_takeover_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_takeover_stack, uniq)
    script = _failing_placement(lose_worker_at="fail_written")
    session_id = await opened(api, await template(api, uniq, kind_settings=script))
    # The send's answer is the lost worker's: its holder ended before the input's turn could start.
    sending = asyncio.ensure_future(api.post(f"/api/sessions/{session_id}/input", json={"text": "queued"}))
    await asyncio.to_thread(respawn_after_the_engine_ended_it, sessions_takeover_stack)
    await send_abandoned(sending)

    failed = await event(api, session_id, "session.failed", deadline=TAKE_OVER_DEADLINE)
    assert failed["data"] == _FAILURE
    assert await turn_reply(api, session_id, deadline=TAKE_OVER_DEADLINE) == "echo: queued"
    names = await event_names(api, session_id)
    assert (names.count("session.failed"), names.count("turn.started"), "input.dropped" in names) == (1, 1, False)
    assert names.index("session.failed") < names.index("turn.started")
    await close(api, session_id)


async def test_a_kind_s_own_task_that_raises_fails_the_session_with_what_it_raised(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    script = {"engine_event": "noticed", "engine_event_at": "start", "hold_before_open": True}
    session_id = await opened(api, await template(api, uniq, keep_running=True, kind_settings=script))

    failed = await event(api, session_id, "session.failed")
    assert failed["data"] == {
        "code": ENGINE_TASK_FAILED_CODE,
        "message": "the script holds or presents twice an engine event with no signal_dir",
    }
    await state(api, session_id, "failed", compute="none")
    await close(api, session_id)
