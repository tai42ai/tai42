"""A bridge call's ask: the tool a turn calls through the bridge asks the session's person, the call waiting for its
end — the answer handed to that call alone, a person's cancel through the route or the CLI failing the call with the
withdrawal while its turn goes on, and a holder lost under it withdrawing that call's ask ``worker lost`` — the
turn's own ask pending beside it kept, acknowledged to the kind at the take-over, and the turn going on with it.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from tai42_e2e.holding_worker import TAKE_OVER_DEADLINE, lose_the_holder
from tai42_e2e.httpapi import ApiClient, refusal_of
from tai42_e2e.pending_asks import left_the_inbox, pending_items
from tai42_e2e.session_files import attach_acknowledged
from tai42_e2e.session_log import event, events_named, turn_reply
from tai42_e2e.session_rows import state
from tai42_e2e.session_setup import close, opened, person_key, template
from tai42_e2e.stack import TaiStack
from tai42_e2e.tai_cli import run_tai

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:e2e-fake-kind")

#: The platform's own ask tool, the tool a turn's bridge call asks through.
ASK_TOOL = "ask"


def _owner(stack: TaiStack, uniq: Callable[[str], str]) -> tuple[ApiClient, str]:
    """A person's client through a seeded key of its own, and that key's token."""
    key = person_key(stack, uniq)
    return key.api(stack.base_url()), key.token


async def _calling(api: ApiClient, uniq: Callable[[str], str], **script: Any) -> str:
    """A session whose first turn calls the ask tool through the bridge as ``script`` says; its id."""
    agent = await template(api, uniq, tools=[ASK_TOOL], kind_settings={"call_tool": ASK_TOOL, **script})
    session_id = await opened(api, agent)
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "go"})
    return session_id


async def _pending_questions(api: ApiClient) -> list[str]:
    return [item["question"] for item in await pending_items(api)]


async def _cancelled_call(api: ApiClient, session_id: str, ask_id: str) -> None:
    """The cancelled ask's call failed with the withdrawal, its turn going on to its end, the ask gone from the inbox
    and every later act refused with it."""
    withdrawn_text = f"ask {ask_id} was withdrawn (cancelled)"
    withdrawn = await event(api, session_id, "ask.withdrawn")
    assert withdrawn["data"] == {"ask_id": ask_id, "cause": "cancelled"}
    (asked,) = await events_named(api, session_id, "ask")
    result = await event(api, session_id, "bridge.result")
    assert (result["data"]["call_id"], result["data"]["ok"], result["data"]["error"]) == (
        asked["data"]["call_id"],
        False,
        withdrawn_text,
    )
    assert json.loads(await turn_reply(api, session_id)) == {"ok": False, "result": None, "error": withdrawn_text}
    assert asked["data"]["question"] not in await _pending_questions(api)
    assert await refusal_of(api, "POST", f"/api/interactions/{ask_id}/answer", json={"answer": "late"}) == (
        409,
        withdrawn_text,
    )
    assert await refusal_of(api, "POST", f"/api/interactions/{ask_id}/cancel") == (409, withdrawn_text)


async def test_a_person_s_cancel_through_the_route_fails_the_bridge_call_and_its_turn_goes_on(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, _token = _owner(sessions_stack, uniq)
    session_id = await _calling(api, uniq, call_arguments={"question": uniq("which-branch")})
    asked = await event(api, session_id, "ask")
    ask_id = str(asked["data"]["ask_id"])
    assert asked["data"]["call_id"]
    await state(api, session_id, "waiting")

    assert await api.post(f"/api/interactions/{ask_id}/cancel") == {"interaction_id": ask_id, "status": "cancelled"}

    await _cancelled_call(api, session_id, ask_id)
    await close(api, session_id)


async def test_a_person_s_cancel_through_the_cli_fails_the_bridge_call_and_its_turn_goes_on(
    sessions_stack: TaiStack, uniq: Callable[[str], str], tmp_path: Path
) -> None:
    api, token = _owner(sessions_stack, uniq)
    session_id = await _calling(api, uniq, call_arguments={"question": uniq("which-region")})
    ask_id = str((await event(api, session_id, "ask"))["data"]["ask_id"])
    origin = sessions_stack.origin(sessions_stack.port_a)

    cancelled = await asyncio.to_thread(run_tai, origin, token, tmp_path, "interactions", "cancel", ask_id)
    assert cancelled.returncode == 0, cancelled.stderr
    assert json.loads(cancelled.stdout) == {"interaction_id": ask_id, "status": "cancelled"}

    await _cancelled_call(api, session_id, ask_id)
    again = await asyncio.to_thread(run_tai, origin, token, tmp_path, "interactions", "cancel", ask_id)
    assert again.returncode != 0
    assert f"ask {ask_id} was withdrawn (cancelled)" in again.stdout + again.stderr
    await close(api, session_id)


async def test_two_bridge_calls_asking_side_by_side_each_take_their_own_answer(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, _token = _owner(sessions_stack, uniq)
    first, second = uniq("first-question"), uniq("second-question")
    session_id = await _calling(api, uniq, call_arguments_each=[{"question": first}, {"question": second}])
    await event(api, session_id, "ask", count=2)
    asks = {frame["data"]["question"]: frame["data"] for frame in await events_named(api, session_id, "ask")}
    assert asks[first]["call_id"] != asks[second]["call_id"]
    assert {first, second} <= set(await _pending_questions(api))
    await state(api, session_id, "waiting")

    await api.post(f"/api/interactions/{asks[first]['ask_id']}/answer", json={"answer": "to the first"})
    await event(api, session_id, "ask.answered")
    await state(api, session_id, "waiting")
    await api.post(f"/api/interactions/{asks[second]['ask_id']}/answer", json={"answer": "to the second"})

    results = json.loads(await turn_reply(api, session_id))
    assert [result["result"]["answer"] for result in results] == ["to the first", "to the second"]
    assert all(result["ok"] for result in results)
    await state(api, session_id, "idle")
    await close(api, session_id)


async def test_a_bridge_call_s_ask_is_withdrawn_worker_lost_with_its_lost_call(
    sessions_takeover_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, _token = _owner(sessions_takeover_stack, uniq)
    session_id = await _calling(api, uniq, call_arguments={"question": uniq("merge-it")})
    asked = await event(api, session_id, "ask")
    ask_id, call_id = str(asked["data"]["ask_id"]), str(asked["data"]["call_id"])

    await lose_the_holder(sessions_takeover_stack, session_id)

    withdrawn = await event(api, session_id, "ask.withdrawn", deadline=TAKE_OVER_DEADLINE)
    assert withdrawn["data"] == {"ask_id": ask_id, "cause": "worker lost"}
    await left_the_inbox(api, ask_id)
    result = await event(api, session_id, "bridge.result", deadline=TAKE_OVER_DEADLINE)
    assert result["data"] == {
        "call_id": call_id,
        "name": ASK_TOOL,
        "ok": False,
        "error": f"call {call_id} was lost with its worker",
    }
    assert await refusal_of(api, "POST", f"/api/interactions/{ask_id}/answer", json={"answer": "late"}) == (
        409,
        f"ask {ask_id} was withdrawn (worker lost)",
    )
    await close(api, session_id)


async def test_a_lost_call_s_ask_is_withdrawn_alone_and_the_turn_s_own_ask_beside_it_is_kept(
    sessions_takeover_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, _token = _owner(sessions_takeover_stack, uniq)
    own_question, call_question = uniq("deploy-now"), uniq("which-region")
    script = {
        "ask": {"question": own_question, "answer_format": "confirm"},
        "ask_beside": {"tool": ASK_TOOL, "arguments": {"question": call_question}},
    }
    session_id = await opened(api, await template(api, uniq, tools=[ASK_TOOL], kind_settings=script))
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "go"})
    await event(api, session_id, "ask", count=2)
    asks = {frame["data"]["question"]: frame for frame in await events_named(api, session_id, "ask")}
    own, of_call = asks[own_question], asks[call_question]
    own_id, call_ask_id = str(own["data"]["ask_id"]), str(of_call["data"]["ask_id"])
    call_id = str(of_call["data"]["call_id"])
    assert own["data"].get("call_id") is None
    await state(api, session_id, "waiting")

    await lose_the_holder(sessions_takeover_stack, session_id)

    withdrawn = await event(api, session_id, "ask.withdrawn", deadline=TAKE_OVER_DEADLINE)
    assert withdrawn["data"] == {"ask_id": call_ask_id, "cause": "worker lost"}
    await left_the_inbox(api, call_ask_id)
    lost = f"call {call_id} was lost with its worker"
    result = await event(api, session_id, "bridge.result", deadline=TAKE_OVER_DEADLINE)
    assert result["data"] == {"call_id": call_id, "name": ASK_TOOL, "ok": False, "error": lost}
    acknowledged = await attach_acknowledged(api, session_id)
    assert acknowledged["asks"] == [
        {"ask_id": own_id, "frame_id": own["frame_id"], "turn": own["turn"], "work_id": None}
    ]
    await state(api, session_id, "waiting", deadline=TAKE_OVER_DEADLINE)
    pending = await _pending_questions(api)
    assert own_question in pending
    assert call_question not in pending
    assert await refusal_of(api, "POST", f"/api/interactions/{call_ask_id}/answer", json={"answer": "late"}) == (
        409,
        f"ask {call_ask_id} was withdrawn (worker lost)",
    )

    await api.post(f"/api/interactions/{own_id}/answer", json={"answer": True})

    # The kind took the turn up: it presented the lost call again, read the loss as its error, and its own ask's answer.
    reply = json.loads((await turn_reply(api, session_id, deadline=TAKE_OVER_DEADLINE)).removeprefix("echo: "))
    assert reply == {
        "call": {"ok": False, "result": None, "error": lost},
        "ask": {"outcome": "answered", "answer": {"answer": True, "reply_to": None, "params": None}},
    }
    ended = await events_named(api, session_id, "turn.ended")
    assert [frame["data"]["stopped"] for frame in ended] == [False]
    for name in ("turn.started", "bridge.call", "bridge.result", "ask.withdrawn"):
        assert len(await events_named(api, session_id, name)) == 1, name
    await close(api, session_id)
