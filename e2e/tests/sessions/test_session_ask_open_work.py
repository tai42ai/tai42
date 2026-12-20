"""An ask of open work: raised between turns through the work a turn started, it leaves the session ``idle``; its
answer is handed to the work's waiting bridge call while no turn runs, the work's end withdraws it ``work ended``
while a turn runs beside it — the pending ask of a second work that turn leaves open staying —, and the kind's own
ask of open work naming ``on_expiry: kill`` is refused at its raise.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from tai42_skeleton.sessions.actor.asks import OPEN_WORK_KILL_REFUSAL

from tai42_e2e.httpapi import ApiClient, refusal_of
from tai42_e2e.pending_asks import left_the_inbox, pending_ids
from tai42_e2e.session_deadline import SESSION_DEADLINE
from tai42_e2e.session_log import event, events_named
from tai42_e2e.session_rows import state
from tai42_e2e.session_setup import close, opened, person, template
from tai42_e2e.stack import TaiStack
from tai42_e2e.waiting import wait_for_async
from tai42_e2e_kinds.engine import work_acts_path

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:e2e-fake-kind")

#: The platform's own ask tool, the tool the work's bridge call asks through.
ASK_TOOL = "ask"


async def _working(api: ApiClient, uniq: Callable[[str], str], **script: Any) -> tuple[str, str]:
    """A session whose first turn starts a work that acts once the turn ended, as ``script`` says: its id and the
    work's id."""
    agent = await template(api, uniq, tools=[ASK_TOOL], kind_settings={"background": True, **script})
    session_id = await opened(api, agent)
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "start the work"})
    started = await event(api, session_id, "background.started")
    await event(api, session_id, "turn.ended")
    return session_id, str(started["data"]["work_id"])


async def _work_acts(api: ApiClient, session_id: str, work_id: str) -> dict[str, Any]:
    """What the work ``work_id``'s acts raised and returned, once the engine wrote them to its workspace."""

    async def written() -> dict[str, Any] | None:
        read = await api.request_raw("GET", f"/api/sessions/{session_id}/files/{work_acts_path(work_id)}")
        return read.json() if read.status_code == 200 else None

    return await wait_for_async(written, deadline=SESSION_DEADLINE, message=f"session {session_id}'s work never acted")


async def test_an_ask_of_open_work_leaves_the_session_idle_and_its_answer_reaches_the_waiting_call(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    session_id, work_id = await _working(
        api, uniq, work_call_tool=ASK_TOOL, work_call_arguments={"question": uniq("keep-the-cache")}
    )
    asked = await event(api, session_id, "ask")
    assert (asked["work_id"], "work_id" in asked["data"]) == (work_id, False)
    assert asked["data"]["call_id"]
    await state(api, session_id, "idle")

    await api.post(f"/api/interactions/{asked['data']['ask_id']}/answer", json={"answer": "keep it"})

    acts = await _work_acts(api, session_id, work_id)
    assert acts["bridge.call"]["ok"] is True
    assert acts["bridge.call"]["result"]["answer"] == "keep it"
    assert (await events_named(api, session_id, "turn.started"))[-1]["turn"] == 1
    await state(api, session_id, "idle")
    await close(api, session_id)


async def test_an_ask_of_open_work_is_withdrawn_work_ended_when_its_work_ends_beside_a_turn(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    session_id, work_id = await _working(
        api, uniq, work_call_tool=ASK_TOOL, work_call_arguments={"question": uniq("drop-the-cache")}
    )
    asked = await event(api, session_id, "ask")
    ask_id = str(asked["data"]["ask_id"])

    # The next turn starts beside the pending ask, and the fake engine finishes the open work first in it.
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "beside it"})

    withdrawn = await event(api, session_id, "ask.withdrawn")
    assert withdrawn["data"] == {"ask_id": ask_id, "cause": "work ended"}
    await left_the_inbox(api, ask_id)
    (finished,) = await events_named(api, session_id, "background.finished")
    assert finished["data"]["work_id"] == work_id
    withdrawn_text = f"ask {ask_id} was withdrawn (work ended)"
    acts = await _work_acts(api, session_id, work_id)
    assert (acts["bridge.call"]["ok"], acts["bridge.call"]["error"]) == (False, withdrawn_text)
    await event(api, session_id, "turn.ended", count=2)
    assert await refusal_of(api, "POST", f"/api/interactions/{ask_id}/answer", json={"answer": "late"}) == (
        409,
        withdrawn_text,
    )
    await close(api, session_id)


async def test_the_kind_s_ask_of_open_work_naming_kill_is_refused_at_its_raise(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    session_id, work_id = await _working(api, uniq, work_ask={"question": "End it at expiry?", "on_expiry": "kill"})

    assert await _work_acts(api, session_id, work_id) == {"ask": OPEN_WORK_KILL_REFUSAL}
    assert await events_named(api, session_id, "ask") == []
    await state(api, session_id, "idle")
    await close(api, session_id)


async def test_a_work_s_end_withdraws_its_own_ask_and_leaves_a_second_work_s_ask_pending(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    script = {
        "background_works": 2,
        "finish_works": 1,
        "work_call_tool": ASK_TOOL,
        "work_call_arguments": {"question": uniq("rotate-the-keys")},
    }
    session_id, ending = await _working(api, uniq, **script)
    started = await events_named(api, session_id, "background.started")
    assert started[0]["data"]["work_id"] == ending
    staying = str(started[1]["data"]["work_id"])
    await event(api, session_id, "ask", count=2)
    asks = {frame["work_id"]: str(frame["data"]["ask_id"]) for frame in await events_named(api, session_id, "ask")}
    await state(api, session_id, "idle")

    # The next turn ends the older work alone, the younger one still open beside it.
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "beside them"})

    await event(api, session_id, "background.finished")
    await event(api, session_id, "turn.ended", count=2)
    finished = [frame["data"]["work_id"] for frame in await events_named(api, session_id, "background.finished")]
    assert finished == [ending]
    work_ended = [(frame["work_id"], frame["data"]) for frame in await events_named(api, session_id, "ask.withdrawn")]
    assert work_ended == [(ending, {"ask_id": asks[ending], "cause": "work ended"})]
    await left_the_inbox(api, asks[ending])
    ended_acts = await _work_acts(api, session_id, ending)
    assert ended_acts["bridge.call"]["error"] == f"ask {asks[ending]} was withdrawn (work ended)"
    pending = await pending_ids(api)
    assert asks[staying] in pending
    assert asks[ending] not in pending

    await api.post(f"/api/interactions/{asks[staying]}/answer", json={"answer": "rotated"})

    staying_acts = await _work_acts(api, session_id, staying)
    assert staying_acts["bridge.call"]["ok"] is True
    assert staying_acts["bridge.call"]["result"]["answer"] == "rotated"
    await close(api, session_id)
