"""The session's one queue: an input sent while a turn runs waits and starts at the turn's end, and a stop reaches
the running turn alone, never the input behind it; a stop written while the holder executes the turn's first stop
stops nothing; a command sent through a worker that does not hold the session waits for the holder, which runs it.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.holding_worker import holding_process, port_beside
from tai42_e2e.seeding import seed_editor_principal
from tai42_e2e.session_log import event, events, events_named
from tai42_e2e.session_rows import state
from tai42_e2e.session_setup import close, opened, person, template
from tai42_e2e.session_store import start_the_first_turn
from tai42_e2e.stack import TaiStack

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:e2e-fake-kind")

#: How long the fake kind's interrupt takes, so a second stop reaches the route while the first is executed.
SLOW_INTERRUPT_SECONDS = 3.0


async def test_an_input_sent_while_a_turn_runs_waits_and_a_stop_reaches_the_running_turn_alone(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    session_id = await opened(api, await template(api, uniq, kind_settings={"hold": True}))
    first = await start_the_first_turn(sessions_stack, api, session_id, "one")
    waiting = await api.post(f"/api/sessions/{session_id}/input", json={"text": "two"})
    assert waiting["turn"] is None

    assert await api.post(f"/api/sessions/{session_id}/stop", json={}) == {"turn": 1}
    second = await event(api, session_id, "turn.started", count=2)
    assert second["turn"] == 2
    log = await events(api, session_id)
    queued = [frame["data"]["input_id"] for frame in log if frame["event"] == "input.queued"]
    # The first input is logged queued too where another worker held the session and had not taken it yet.
    assert [sent for sent in queued if sent != first] == [waiting["input_id"]]
    names = [(frame["event"], frame["turn"]) for frame in log]
    assert names.index(("turn.ended", 1)) < names.index(("turn.started", 2))
    (ended,) = [frame for frame in log if frame["event"] == "turn.ended"]
    assert ended["data"]["stopped"] is True
    assert "input.dropped" not in [frame["event"] for frame in log]

    assert await api.post(f"/api/sessions/{session_id}/stop", json={}) == {"turn": 2}
    await event(api, session_id, "turn.ended", count=2)
    await close(api, session_id)


@pytest.mark.needs("topology:replicas")
async def test_a_command_sent_through_another_worker_waits_for_the_holder_and_runs_there(
    sessions_takeover_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    owner = uniq("session-owner").replace("_", "-")
    key = seed_editor_principal(
        sessions_takeover_stack.infra, sessions_takeover_stack.resources, owner_id=owner, key_id=f"{owner}-key"
    )
    api = key.api(sessions_takeover_stack.base_url())
    session_id = await opened(api, await template(api, uniq, kind_settings={"hold": True}))
    first = await start_the_first_turn(sessions_takeover_stack, api, session_id, "one")
    holder = await holding_process(sessions_takeover_stack, session_id)
    other = key.api(sessions_takeover_stack.base_url(port_beside(sessions_takeover_stack, holder)))

    waiting = await other.post(f"/api/sessions/{session_id}/input", json={"text": "two"})
    assert waiting["turn"] is None
    assert await other.post(f"/api/sessions/{session_id}/stop", json={}) == {"turn": 1}
    second = await event(other, session_id, "turn.started", count=2)
    assert second["turn"] == 2
    log = await events(other, session_id)
    (ended,) = [frame for frame in log if frame["event"] == "turn.ended"]
    assert (ended["turn"], ended["data"]["stopped"]) == (1, True)
    queued = [frame["data"]["input_id"] for frame in log if frame["event"] == "input.queued"]
    # The first input is logged queued too where another worker held the session and had not taken it yet.
    assert [sent for sent in queued if sent != first] == [waiting["input_id"]]

    assert await other.post(f"/api/sessions/{session_id}/stop", json={}) == {"turn": 2}
    await event(other, session_id, "turn.ended", count=2)
    await close(other, session_id)


async def test_a_stop_written_as_its_turn_ended_does_not_stop_the_next_turn(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    script = {"hold": True, "interrupt_seconds": SLOW_INTERRUPT_SECONDS}
    session_id = await opened(api, await template(api, uniq, kind_settings=script))
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "one"})
    await event(api, session_id, "turn.started")
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "two"})
    assert await api.post(f"/api/sessions/{session_id}/stop", json={}) == {"turn": 1}
    # The holder waits in the slow interrupt; turn 1 is still open in the log when the second stop reads it.
    assert await api.post(f"/api/sessions/{session_id}/stop", json={}) == {"turn": 1}

    second = await event(api, session_id, "turn.started", count=2)
    assert second["turn"] == 2
    await state(api, session_id, "running")
    ended = await events_named(api, session_id, "turn.ended")
    assert [(frame["turn"], frame["data"]["stopped"]) for frame in ended] == [(1, True)]

    assert await api.post(f"/api/sessions/{session_id}/stop", json={}) == {"turn": 2}
    last = await event(api, session_id, "turn.ended", count=2)
    assert (last["turn"], last["data"]["stopped"]) == (2, True)
    await close(api, session_id)
