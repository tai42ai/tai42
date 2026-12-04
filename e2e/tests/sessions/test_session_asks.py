"""A session's asks: the kind's ``rt.ask`` raised as the session's, its end handed to the kind through the ``answer``
command and told by who resolved it — an answer, whatever its value, a person's cancel, the expiry —, every later act
on it meeting the withdrawal; a pending ask acknowledged to the kind at a take-over, and an answer whose holder was
lost before its hand-off handed again by the next holder; an ask of a session a service principal's key opened read
by that key and the administrators, streamed to them and answered by them, and by no member.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e.interaction_records import stored_address
from tai42_e2e.keys import create_service_owner, mint_admin_key, mint_key_for, provision_operator, provision_owner
from tai42_e2e.pending_asks import find_pending, streamed_ask, visible_pending
from tai42_e2e.session_driving import (
    SESSION_DEADLINE,
    TAKE_OVER_DEADLINE,
    attach_acknowledged,
    close,
    engine_acts,
    event,
    events_named,
    left_the_inbox,
    lose_the_holder,
    opened,
    person,
    refusal_of,
    respawn_after_the_engine_ended_it,
    state,
    template,
    turn_reply,
)
from tai42_e2e.stack import TaiStack
from tai42_e2e.waiting import wait_for_async

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:e2e-fake-kind")


def _asking(question: str, script: dict[str, Any] | None = None, **ask: Any) -> dict[str, Any]:
    return {"kind_settings": {**(script or {}), "ask": {"question": question, **ask}}}


async def _asked(
    api: Any, uniq: Callable[[str], str], question: str, script: dict[str, Any] | None = None, **ask: Any
) -> tuple[str, str]:
    """A session whose first turn asks ``question`` under ``script``, waiting on it: its id and the ask's id."""
    session_id = await opened(api, await template(api, uniq, **_asking(question, script, **ask)))
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "go"})
    asked = await event(api, session_id, "ask")
    return session_id, str(asked["data"]["ask_id"])


async def test_the_kind_s_ask_waits_and_its_answer_reaches_the_kind(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    session_id, ask_id = await _asked(api, uniq, "Deploy now?", answer_format="confirm")
    asked = await event(api, session_id, "ask")
    assert asked["data"]["question"] == "Deploy now?"
    assert asked["data"]["answer_format"] == "confirm"
    assert asked["data"]["on_expiry"] == "resume"
    assert asked["frame_id"]
    await state(api, session_id, "waiting")

    await api.post(f"/api/interactions/{ask_id}/answer", json={"answer": True})

    answered = await event(api, session_id, "ask.answered")
    assert answered["data"]["ask_id"] == ask_id
    assert not str(answered["data"]["by"]).startswith("system:")
    reply = json.loads((await turn_reply(api, session_id)).removeprefix("echo: "))
    assert reply == {"outcome": "answered", "answer": {"answer": True, "reply_to": None, "params": None}}
    await state(api, session_id, "idle")
    await close(api, session_id)


async def test_a_person_s_text_answer_withdrawn_reaches_the_kind_as_the_answer_it_is(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    session_id, ask_id = await _asked(api, uniq, "How did it go?")

    await api.post(f"/api/interactions/{ask_id}/answer", json={"answer": "withdrawn"})

    answered = await event(api, session_id, "ask.answered")
    assert answered["data"]["ask_id"] == ask_id
    assert await events_named(api, session_id, "ask.withdrawn") == []
    reply = json.loads((await turn_reply(api, session_id)).removeprefix("echo: "))
    assert reply == {"outcome": "answered", "answer": {"answer": "withdrawn", "reply_to": None, "params": None}}
    await close(api, session_id)


async def test_a_person_s_cancel_reaches_the_kind_as_withdrawn_cancelled(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    session_id, ask_id = await _asked(api, uniq, "Keep going?")

    cancelled = await api.post(f"/api/interactions/{ask_id}/cancel")
    assert cancelled == {"interaction_id": ask_id, "status": "cancelled"}

    withdrawn = await event(api, session_id, "ask.withdrawn")
    assert withdrawn["data"] == {"ask_id": ask_id, "cause": "cancelled"}
    reply = json.loads((await turn_reply(api, session_id)).removeprefix("echo: "))
    assert reply == {"outcome": "withdrawn", "cause": "cancelled"}
    assert await refusal_of(api, "POST", f"/api/interactions/{ask_id}/answer", json={"answer": "late"}) == (
        409,
        f"ask {ask_id} was withdrawn (cancelled)",
    )
    await close(api, session_id)


async def test_the_expiry_reaches_the_kind_as_expired(sessions_stack: TaiStack, uniq: Callable[[str], str]) -> None:
    api = person(sessions_stack, uniq)
    session_id, ask_id = await _asked(api, uniq, "Still there?", expiry_seconds=2)

    expired = await event(api, session_id, "ask.expired", deadline=SESSION_DEADLINE * 2)
    assert expired["data"] == {"ask_id": ask_id, "on_expiry": "resume"}
    reply = json.loads((await turn_reply(api, session_id)).removeprefix("echo: "))
    assert reply == {"outcome": "expired"}
    await close(api, session_id)


async def test_an_expiry_with_kill_stops_the_turn(sessions_stack: TaiStack, uniq: Callable[[str], str]) -> None:
    api = person(sessions_stack, uniq)
    session_id, ask_id = await _asked(api, uniq, "Still there?", expiry_seconds=2, on_expiry="kill")

    ended = await event(api, session_id, "turn.ended", deadline=SESSION_DEADLINE * 2)
    assert ended["data"]["stopped"] is True
    assert ended["data"]["cause"] == "ask expired"
    (expired,) = await events_named(api, session_id, "ask.expired")
    assert expired["data"] == {"ask_id": ask_id, "on_expiry": "kill"}
    await close(api, session_id)


async def test_a_stop_withdraws_the_turn_s_pending_ask(sessions_stack: TaiStack, uniq: Callable[[str], str]) -> None:
    api = person(sessions_stack, uniq)
    session_id, ask_id = await _asked(api, uniq, "Which branch?")

    await api.post(f"/api/sessions/{session_id}/stop", json={})

    withdrawn = await event(api, session_id, "ask.withdrawn")
    assert withdrawn["data"] == {"ask_id": ask_id, "cause": "stopped"}
    await left_the_inbox(api, ask_id)
    assert await refusal_of(api, "POST", f"/api/interactions/{ask_id}/answer", json={"answer": "main"}) == (
        409,
        f"ask {ask_id} was withdrawn (stopped)",
    )
    await close(api, session_id)


async def test_the_session_s_ask_is_pending_for_its_owner_and_names_its_session(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    session_id, ask_id = await _asked(api, uniq, "Ready?")

    pending = await api.get("/api/interactions?page=1&pageSize=200")
    (frame,) = [item for item in pending["items"] if item["interaction_id"] == ask_id]
    assert frame["question"] == "Ready?"
    owner = (await api.get(f"/api/sessions/{session_id}"))["owner"]
    assert frame["audience"] == owner
    await api.post(f"/api/interactions/{ask_id}/answer", json={"answer": "yes"})
    await event(api, session_id, "ask.answered")
    await close(api, session_id)


async def test_a_service_principal_s_session_ask_is_read_by_its_key_and_the_administrators_alone(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = sessions_stack
    root = stack.api()
    service_id = await create_service_owner(root, uniq)
    _key_id, key_raw = await mint_key_for(root, uniq, service_id)
    service = root.with_token(key_raw)
    administrator = await provision_operator(stack, root, uniq)
    _admin_key_id, admin_key = await mint_admin_key(root, uniq)
    _member_id, member = await provision_owner(stack, root, uniq)
    question = uniq("approve-the-release")
    session_id = await opened(service, await template(service, uniq, **_asking(question)))
    opened_stream = asyncio.Event()
    streaming = asyncio.create_task(streamed_ask(stack, stack.port_a, administrator, question, opened_stream))
    await asyncio.wait_for(opened_stream.wait(), timeout=10.0)
    await service.post(f"/api/sessions/{session_id}/input", json={"text": "go"})
    ask_id = str((await event(service, session_id, "ask"))["data"]["ask_id"])

    assert (await streaming)["audience"] == service_id
    for reader in (administrator, admin_key, key_raw):
        assert (await find_pending(stack, stack.port_a, reader, question))["audience"] == service_id
    assert stored_address(stack, ask_id)["audience_kind"] == "service"
    assert all(question not in json.dumps(item) for item in await visible_pending(stack, stack.port_a, member))
    assert await refusal_of(
        root.with_token(member), "POST", f"/api/interactions/{ask_id}/answer", json={"answer": "no"}
    ) == (
        403,
        "interaction is addressed to another identity",
    )

    await root.with_token(administrator).post(f"/api/interactions/{ask_id}/answer", json={"answer": "yes"})

    answered = await event(service, session_id, "ask.answered")
    assert answered["data"]["ask_id"] == ask_id
    await close(service, session_id)


async def test_a_pending_ask_is_acknowledged_at_a_take_over_and_withdrawn_with_its_lost_turn(
    sessions_takeover_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_takeover_stack, uniq)
    session_id, ask_id = await _asked(api, uniq, "Merge it?")
    asked = await event(api, session_id, "ask")

    lose_the_holder(sessions_takeover_stack)

    withdrawn = await event(api, session_id, "ask.withdrawn", deadline=TAKE_OVER_DEADLINE)
    assert withdrawn["data"] == {"ask_id": ask_id, "cause": "worker lost"}
    acknowledged = await attach_acknowledged(api, session_id)
    assert acknowledged["asks"] == [
        {"ask_id": ask_id, "frame_id": asked["frame_id"], "turn": asked["turn"], "work_id": None}
    ]
    await close(api, session_id)


async def test_an_answer_whose_holder_was_lost_before_the_hand_off_is_handed_again_once(
    sessions_takeover_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = sessions_takeover_stack
    api = person(stack, uniq)
    script = {"lose_worker_at": "answer", "record_engine_acts": True}
    session_id, ask_id = await _asked(api, uniq, "Ship it?", script, answer_format="confirm")
    asked = await event(api, session_id, "ask")

    await api.post(f"/api/interactions/{ask_id}/answer", json={"answer": True})
    respawn_after_the_engine_ended_it(stack)

    acknowledged = await attach_acknowledged(api, session_id)
    assert acknowledged["asks"] == [
        {"ask_id": ask_id, "frame_id": asked["frame_id"], "turn": asked["turn"], "work_id": None}
    ]

    async def read_once() -> list[str] | None:
        acts = await engine_acts(api, session_id)
        return acts if "answer" in acts else None

    acts = await wait_for_async(read_once, deadline=TAKE_OVER_DEADLINE, message="the answer was never handed again")
    assert acts.count("answer") == 1
    assert len(await events_named(api, session_id, "ask")) == 1
    assert len(await events_named(api, session_id, "ask.answered")) == 1
    await close(api, session_id)
