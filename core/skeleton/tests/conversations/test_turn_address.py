"""``turn.address``: every turn names the participant's address its reply goes to, a message's and an event's alike."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest
from tai42_contract.channels import ReplyWindow
from tai42_contract.conversations import (
    ConversationEvent,
    ConversationEventSubmission,
    ConversationRoute,
    Person,
    TargetConversationConfig,
)
from tai42_contract.interactions import PARK_COMPLETION_SUCCEEDED
from tai42_contract.template import TemplatedText

from tai42_skeleton.conversations import delivery_api as delivery_api_module
from tai42_skeleton.conversations.models import ConversationRecord
from tai42_skeleton.conversations.session_replies import send_session_reply
from tai42_skeleton.conversations.thread_ids import person_thread_id
from tai42_skeleton.conversations.turn import api_door as api_door_module
from tai42_skeleton.conversations.turn import completion_delivery as completion_delivery_module
from tai42_skeleton.conversations.turn import event_door as event_door_module
from tai42_skeleton.conversations.turn import intake as intake_module
from tai42_skeleton.conversations.turn import session_turn as session_turn_module
from tai42_skeleton.interactions.hand_over import HandedInput, SessionHandOver
from tai42_skeleton.runs.chokepoint import delivery_fire
from tai42_skeleton.sessions.actor import address_replies as address_replies_module

from .conftest import (
    FakeChannel,
    FakeManager,
    _accepting_callback,
    _connected,
    _settle,
    _store,
    _tool_api_route,
    _tool_channel_route,
    _wire,
    _wire_tool,
    opened_route_turn,
    person_address,
)
from .session_route_wiring import session_route, turn_opening, wire_session_route
from .thread_records import IDENTITY

if TYPE_CHECKING:
    from tai42_skeleton.sessions.inputs import InputRecord

_FIRST, _SECOND = "+15550002222", "+15550003333"
_PERSON_THREAD = person_thread_id("p-1")


def _link(fake, route: ConversationRoute, *addresses: str) -> None:
    """Link ``addresses`` of ``route`` as one person of its target."""
    fake.seed_route(route.route_name)
    fake.seed_target_config(
        TargetConversationConfig(target_kind=route.target_kind, target_name=route.target_name, multichannel=True)
    )
    fake.seed_person(
        Person(
            person_id="p-1",
            target_kind=route.target_kind,
            target_name=route.target_name,
            created_at=datetime.now(UTC),
            addresses=[
                person_address(address, door=route.door, routes=(route.route_name,), our_identity=route.our_identity)
                for address in addresses
            ],
        )
    )


async def _message(address: str, provider_id: str) -> str:
    message_id = await intake_module.accept(
        "twilio", IDENTITY, address, address, "hi", provider_id, medium_message_id=None, reply_to_medium_message_id=None
    )
    await _settle()
    return message_id


async def _event(
    route: ConversationRoute, principal: str, *, address: str | None = None, thread_id: str | None = None
) -> str:
    event = ConversationEvent(event_id="evt-1", kind="provider.update", payload={})
    submission = ConversationEventSubmission(event=event, address=address, thread_id=thread_id)
    result = await event_door_module.submit_event(route.route_name, submission, principal, client_connected=_connected)
    await _settle()
    return result.message_id


async def _record(message_id: str) -> ConversationRecord:
    record = await _store().get_record(message_id)
    assert record is not None
    return record


async def test_a_linked_person_s_message_turn_names_the_address_it_came_from(conversations_env, monkeypatch):
    channel = FakeChannel()
    route = _tool_channel_route()
    _wire(monkeypatch, FakeManager(route), channel)
    _link(conversations_env, route, _FIRST, _SECOND)
    tools = _wire_tool(monkeypatch, lambda kw: "ok")

    await _message(_FIRST, "P1")
    await _message(_SECOND, "P2")

    seen = [(call["arguments"]["sender"], call["arguments"]["turn"]["address"]) for call in tools.calls]
    assert seen == [(_FIRST, _FIRST), (_SECOND, _SECOND)]
    assert [send.recipient for send in channel.sends] == [_FIRST, _SECOND]


@pytest.mark.parametrize(
    ("target", "address"),
    [
        pytest.param({"address": _FIRST}, _FIRST, id="by address"),
        pytest.param({"thread_id": _PERSON_THREAD}, _SECOND, id="by thread id"),
    ],
)
async def test_an_event_turn_on_a_channel_route_names_the_address_its_reply_goes_to(
    conversations_env, monkeypatch, target, address
):
    channel = FakeChannel()
    route = _tool_channel_route()
    _wire(monkeypatch, FakeManager(route), channel)
    _link(conversations_env, route, _FIRST, _SECOND)
    tools = _wire_tool(monkeypatch, lambda kw: "ok")
    await _message(_FIRST, "P1")
    await _message(_SECOND, "P2")
    channel.sends.clear()

    await _event(route, "svc-int", **target)

    arguments = tools.calls[-1]["arguments"]
    assert arguments["sender"] is None
    assert arguments["turn"]["address"] == address
    assert [send.recipient for send in channel.sends] == [address]


@pytest.mark.parametrize(
    ("target", "address"),
    [
        pytest.param({"address": "alice/u-7"}, "alice/u-7", id="by address"),
        pytest.param({"thread_id": _PERSON_THREAD}, "alice/u-8", id="by thread id"),
    ],
)
async def test_an_event_turn_on_an_api_route_names_the_address_its_reply_goes_to(
    conversations_env, monkeypatch, target, address
):
    route = _tool_api_route()
    _wire(monkeypatch, FakeManager(route))
    monkeypatch.setattr(delivery_api_module, "_post_callback", _accepting_callback())
    _link(conversations_env, route, "alice/u-7", "alice/u-8")
    tools = _wire_tool(monkeypatch, lambda kw: "ok")
    for user in ("u-7", "u-8"):
        await api_door_module.submit_api_message(
            route.route_name, user, "hi", "alice", wait_seconds=0, client_connected=_connected
        )
        await _settle()

    message_id = await _event(route, "alice", **target)

    assert [call["arguments"]["turn"]["address"] for call in tools.calls] == ["alice/u-7", "alice/u-8", address]
    assert [call["arguments"]["sender"] for call in tools.calls] == ["alice/u-7", "alice/u-8", None]
    assert (await _record(message_id)).client_address == address


async def test_a_late_reply_s_turn_names_the_address_the_person_last_wrote_from(conversations_env, monkeypatch):
    channel = FakeChannel()
    route = _tool_channel_route(reply_expr="$turn.address")
    _wire(monkeypatch, FakeManager(route), channel)
    _link(conversations_env, route, _FIRST, _SECOND)
    _wire_tool(monkeypatch, lambda kw: "ok")
    parked = await _message(_FIRST, "P1")
    await _message(_SECOND, "P2")
    channel.sends.clear()

    with delivery_fire("c-late"):
        await completion_delivery_module.deliver_tool_completion(
            thread_id=_PERSON_THREAD,
            route_name=route.route_name,
            client_address=_FIRST,
            inbound_kind="message",
            target_name=route.target_name,
            completion_id="c-late",
            result="done",
            status=PARK_COMPLETION_SUCCEEDED,
            message_id=parked,
        )
    await _settle()

    assert [(send.recipient, send.message) for send in channel.sends] == [(_SECOND, _SECOND)]


class _WindowPerAddress(FakeChannel):
    """A channel whose reply window is open for the person's first address alone."""

    async def reply_window(self, *, recipient: str, sender_identity: str | None = None) -> ReplyWindow:
        if recipient == _FIRST:
            return ReplyWindow(state="open", closes_at=datetime(2026, 1, 2, tzinfo=UTC))
        return ReplyWindow(state="closed", closes_at=None)


@pytest.fixture
def handed(monkeypatch) -> dict[str, dict[str, Any]]:
    """The ``reply_to`` each message's input was handed over to its session with, by the message's record."""
    inputs: dict[str, dict[str, Any]] = {}

    async def hand_over(request: SessionHandOver) -> HandedInput:
        assert request.reply_to is not None
        inputs[request.reply_to["message_id"]] = request.reply_to
        return HandedInput(session_id="s-1", input_id=request.input_id, turn=None)

    async def until_input_ended(session_id: str, input_id: str) -> None:
        return None

    monkeypatch.setattr(session_turn_module, "hand_over", hand_over)
    monkeypatch.setattr(session_turn_module, "until_input_ended", until_input_ended)
    monkeypatch.setattr(address_replies_module, "send_address_reply", send_session_reply)
    return inputs


@pytest.mark.parametrize("target_kind", ["agent", "session"])
@pytest.mark.parametrize("addresses", [(_FIRST,), (_FIRST, _SECOND)], ids=["one address", "two addresses"])
@pytest.mark.parametrize("started_by", ["message", "event by address", "event by thread id"])
async def test_a_session_s_turn_names_the_address_its_reply_is_sent_to(
    conversations_env, monkeypatch, handed, target_kind, addresses, started_by
):
    channel = _WindowPerAddress()
    start = TemplatedText(content="{text: ([.sender, .turn.address, .turn.reply_window.state] | tojson)}")
    route = session_route(target_kind).model_copy(update={"start_expr": start})
    wire_session_route(monkeypatch, route, channel=channel, multichannel=True)
    _link(conversations_env, route, *addresses)
    message_id = await _message(_FIRST, "P1")
    if started_by == "event by address":
        message_id = await _event(route, "svc-int", address=_FIRST)
    elif started_by == "event by thread id":
        message_id = await _event(route, "svc-int", thread_id=(await _record(message_id)).thread_id)
    if len(addresses) > 1:
        # The person writes from their other address before the turn starts.
        assert (await _record(message_id)).thread_id == _PERSON_THREAD
        await _message(_SECOND, "P2")

    opened = await opened_route_turn(turn_opening(message_id, "hi"))
    address = address_replies_module.input_address(
        cast("InputRecord", SimpleNamespace(input_id="i-1", reply_to=handed[message_id]))
    )
    assert address is not None
    await address_replies_module._send("session-s-1-1", address, text="the answer", session_id="s-1")
    await _settle()

    sender = _FIRST if started_by == "message" else None
    assert json.loads(opened.input.text or "") == [sender, _FIRST, "open"]
    assert [send.recipient for send in channel.sends] == [_FIRST]
