"""The address a session's turn answers: the route its turn came through — an input's turn's from the input's
``reply_to``, an engine-originated turn's from the route and key the record's ``origin`` names, a linked person's key
the address the person last wrote from on the route — and the channel that route's door carries, with the route's
identity and name there."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest
from tai42_contract.sessions import SessionOrigin, SessionOriginKind, SessionOriginRecord

from tai42_skeleton.conversations import cache as cache_module
from tai42_skeleton.interactions.session_ask import AnsweredAddress
from tai42_skeleton.sessions.actor import asks as asks_module
from tai42_skeleton.sessions.actor.held import HeldSession
from tai42_skeleton.sessions.inputs import InputRecord

_SESSION = "s-1"


def _origin(key: str, *, kind: SessionOriginKind = "route", name: str = "opener") -> SessionOrigin:
    return SessionOrigin(record=SessionOriginRecord(kind=kind, name=name), key=key)


def _held(origin: SessionOrigin | None) -> HeldSession:
    return cast("HeldSession", SimpleNamespace(session_id=_SESSION, record=SimpleNamespace(origin=origin)))


def _input(reply_to: dict[str, Any] | None) -> InputRecord:
    return InputRecord(
        input_id="i-1",
        session_id=_SESSION,
        received_at=datetime.now(UTC),
        text="go",
        attachments=[],
        door="channel:stub",
        key=None,
        reply_to=reply_to,
        turn=1,
    )


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """The turn's input (``None``: no input started it), the routes by name, each a door, the addresses each person
    holds, all on ``opener``, and each thread's writers by route and thread, newest first."""
    state = SimpleNamespace(input=None, routes={}, read_turns=[], people={"p-1": ["+15550177"]}, writers={})

    async def input_of_turn(session_id: str, turn: int) -> InputRecord | None:
        state.read_turns.append((session_id, turn))
        return state.input

    class Records:
        async def iter_thread_records(self, route_names: list[str], thread_id: str) -> AsyncIterator[Any]:
            for route_name in route_names:
                for address in state.writers.get((route_name, thread_id), []):
                    yield SimpleNamespace(origin="inbound", route_name=route_name, client_address=address)

    class Persons:
        async def get_by_id_or_survivor(self, person_id: str) -> Any:
            held = state.people.get(person_id)
            if held is None:
                return None
            return SimpleNamespace(addresses=[SimpleNamespace(routes=["opener"], address=address) for address in held])

    class Routes:
        records = Records()
        persons = Persons()

        async def get_route(self, name: str) -> Any:
            door = state.routes.get(name)
            if door is None:
                return None
            return SimpleNamespace(route_name=name, door=door, our_identity=f"{name}-identity")

    monkeypatch.setattr(asks_module, "input_of_turn", input_of_turn)
    monkeypatch.setattr(asks_module, "get_conversations_manager", Routes)
    monkeypatch.setattr(cache_module, "get_conversations_manager", Routes)
    return state


async def test_an_input_s_turn_is_addressed_to_the_input_s_reply_to(world: SimpleNamespace) -> None:
    world.input = _input({"route": "line", "address": "+15550100", "message_id": "m-1", "inbound_kind": "message"})
    world.routes = {"line": "channel:stub", "opener": "channel:other"}

    address = await asks_module._answered_address(_held(_origin("+15550199")), 1)

    assert address == AnsweredAddress("stub", "+15550100", "line-identity", "line")
    assert world.read_turns == [(_SESSION, 1)]


async def test_an_input_with_no_reply_to_is_addressed_nowhere_whatever_the_record_s_origin(
    world: SimpleNamespace,
) -> None:
    world.input = _input(None)
    world.routes = {"opener": "channel:other"}

    assert await asks_module._answered_address(_held(_origin("+15550199")), 1) is None


async def test_an_engine_originated_turn_is_addressed_to_the_record_s_origin(world: SimpleNamespace) -> None:
    world.routes = {"opener": "channel:stub"}

    address = await asks_module._answered_address(_held(_origin("+15550199")), 2)

    assert address == AnsweredAddress("stub", "+15550199", "opener-identity", "opener")
    assert world.read_turns == [(_SESSION, 2)]


async def test_an_engine_originated_turn_of_a_linked_person_s_session_is_addressed_where_they_last_wrote_from(
    world: SimpleNamespace,
) -> None:
    world.routes = {"opener": "channel:stub"}
    world.writers = {("opener", "bridge:@person:p-1"): ["+15550177"]}

    address = await asks_module._answered_address(_held(_origin("@person:p-1")), 2)

    assert address == AnsweredAddress("stub", "+15550177", "opener-identity", "opener")


async def test_an_engine_originated_turn_is_not_addressed_to_an_address_the_person_unlinked(
    world: SimpleNamespace,
) -> None:
    world.routes = {"opener": "channel:stub"}
    world.writers = {("opener", "bridge:@person:p-1"): ["+15550199", "+15550177"]}

    address = await asks_module._answered_address(_held(_origin("@person:p-1")), 2)

    assert address == AnsweredAddress("stub", "+15550177", "opener-identity", "opener")


async def test_a_linked_person_who_wrote_nothing_on_the_route_raises(world: SimpleNamespace) -> None:
    world.routes = {"opener": "channel:stub"}

    with pytest.raises(LookupError, match="the route opener its turn 2 came through holds no address of @person:p-1"):
        await asks_module._answered_address(_held(_origin("@person:p-1")), 2)


@pytest.mark.parametrize(
    "origin", [None, _origin("nightly", kind="schedule", name="digest"), _origin("k", kind="hook", name="alerts")]
)
async def test_an_engine_originated_turn_of_a_session_no_route_opened_is_addressed_nowhere(
    world: SimpleNamespace, origin: SessionOrigin | None
) -> None:
    world.routes = {"digest": "channel:stub", "alerts": "channel:stub"}

    assert await asks_module._answered_address(_held(origin), 2) is None


async def test_a_route_whose_door_carries_no_channel_addresses_nothing(world: SimpleNamespace) -> None:
    world.input = _input({"route": "api", "address": "thread-1", "message_id": "m-2", "inbound_kind": "message"})
    world.routes = {"api": "api:conversations-messages"}

    assert await asks_module._answered_address(_held(None), 1) is None


async def test_a_route_whose_door_carries_no_channel_names_its_conversation(world: SimpleNamespace) -> None:
    world.input = _input({"route": "api", "address": "thread-1", "message_id": "m-2", "inbound_kind": "message"})
    world.routes = {"api": "api:conversations-messages"}

    conversation = await asks_module._answered_conversation(_held(None), 1)

    assert conversation is not None
    assert (conversation.route.route_name, conversation.address) == ("api", "thread-1")


async def test_a_linked_person_s_conversation_is_named_where_they_last_wrote_from(world: SimpleNamespace) -> None:
    world.routes = {"opener": "channel:stub"}
    world.writers = {("opener", "bridge:@person:p-1"): ["+15550177"]}

    conversation = await asks_module._answered_conversation(_held(_origin("@person:p-1")), 2)

    assert conversation is not None
    assert (conversation.route.route_name, conversation.address) == ("opener", "+15550177")


async def test_a_linked_person_with_no_address_on_a_route_of_no_channel_is_addressed_nowhere(
    world: SimpleNamespace,
) -> None:
    world.routes = {"opener": "api:conversations-messages"}

    assert await asks_module._answered_address(_held(_origin("@person:p-1")), 2) is None


async def test_a_turn_no_route_opened_names_no_conversation(world: SimpleNamespace) -> None:
    assert (
        await asks_module._answered_conversation(_held(_origin("nightly", kind="schedule", name="digest")), 2) is None
    )


async def test_the_conversation_of_a_route_gone_since_the_turn_raises(world: SimpleNamespace) -> None:
    world.input = _input({"route": "api", "address": "thread-1", "message_id": "m-2", "inbound_kind": "message"})

    with pytest.raises(LookupError, match="the route api its turn 1 came through is gone"):
        await asks_module._answered_conversation(_held(None), 1)


async def test_a_route_gone_since_the_turn_raises(world: SimpleNamespace) -> None:
    world.input = _input({"route": "line", "address": "+15550100", "message_id": "m-1", "inbound_kind": "message"})

    with pytest.raises(LookupError, match="the route line its turn 1 came through is gone"):
        await asks_module._answered_address(_held(None), 1)
