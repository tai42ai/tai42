"""An engine-originated turn after its ``end()``: an emit through it is written as ``error {turn_ended}`` at turn ``0``,
and a bridge call through it and an ``open_turn`` with its frame are refused ``turn <n> ended``, the turn's events as
they were.
"""

from __future__ import annotations

import json
from collections.abc import Callable

import pytest

from tai42_e2e.session_log import event, events
from tai42_e2e.session_setup import close, opened, person, template
from tai42_e2e.stack import TaiStack
from tai42_e2e.waiting import wait_for_async
from tai42_e2e_kinds.engine import ENDED_TURN_ACTS_FILE

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:e2e-fake-kind")


async def test_acts_through_an_ended_engine_turn_are_refused_and_write_nothing_to_the_turn(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    script = {"engine_event": "scheduled-wakeup", "act_after_end": True}
    session_id = await opened(api, await template(api, uniq, keep_running=True, kind_settings=script))
    ended = await event(api, session_id, "turn.ended")

    async def recorded() -> dict[str, str | None] | None:
        answer = await api.request_raw("GET", f"/api/sessions/{session_id}/files/{ENDED_TURN_ACTS_FILE}")
        return json.loads(answer.content) if answer.status_code == 200 else None

    raised = await wait_for_async(recorded, deadline=30.0, message="the engine never acted through its ended turn")
    turn = ended["turn"]
    assert raised == {"emit": None, "bridge.call": f"turn {turn} ended", "open_turn": f"turn {turn} ended"}
    logged = await events(api, session_id)
    (late,) = [frame for frame in logged if frame["event"] == "error"]
    assert (late["turn"], late["data"]) == (0, {"code": "turn_ended", "message": f"turn {turn} ended"})
    names = [frame["event"] for frame in logged]
    assert (names.count("turn.started"), names.count("turn.ended"), names.count("message.final")) == (1, 1, 1)
    await close(api, session_id)
