"""A session route's thread order and overlap: the next message waits for the session's turn, a newer one stops it.

The route delivers a thread's next message once the session's turn on the delivered input ended, holding the
thread's order to that end; the message leaves intake at the delivery. On ``running: cancel`` a newer message
writes the stop act naming the delivered message's input and is the next input; a message the route has not
delivered yet is gathered into the newer one under ``deliver: all``, else is not delivered. A structured event stops
nothing and no message stops it. A message a session took is never handed it a second time.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from typing import Any

import pytest
from tai42_contract.conversations import (
    ConversationEvent,
    ConversationEventSubmission,
    ConversationRoute,
    ConversationTargetKind,
    OverlapPolicy,
    Person,
    PersonAddress,
    TargetConversationConfig,
)
from tai42_contract.sessions import SessionInput
from tai42_kit.clients.testing import client_ctx_yielding
from tai42_kit.time_testing import park_until, poll_until

from tai42_skeleton.conversations import caps as caps_module
from tai42_skeleton.conversations import persons as persons_module
from tai42_skeleton.conversations.models import DeliveryStatus
from tai42_skeleton.conversations.turn import event_door as event_door_module
from tai42_skeleton.conversations.turn import intake as intake_module
from tai42_skeleton.conversations.turn import schedule as schedule_module
from tai42_skeleton.conversations.turn import session_turn as session_turn_module
from tai42_skeleton.interactions import hand_over as hand_over_module
from tai42_skeleton.operations.sessions.session_map import RecordKeyClaim

from .conftest import FakeChannel, FakeManager, _channel_route, _connected, _settle, _store, _wire, record_is
from .session_delivery import every_target_stands

_OUR = "+15550001111"
_ADDR = "+15550002222"
_EVENT = ConversationEvent(event_id="evt-1", kind="provider.update", payload={"n": 1})
#: The event as the session's input text: its id, kind and payload as JSON.
_EVENT_TEXT = json.dumps({"id": "evt-1", "kind": "provider.update", "payload": {"n": 1}})


class _Session:
    """The session the route delivers to: each input's turn runs until the test ends it; each stop is recorded."""

    def __init__(self) -> None:
        self.bodies: list[SessionInput] = []
        self.input_ids: list[str] = []
        self.stops: list[tuple[str, str, str]] = []
        self._ended: dict[str, asyncio.Event] = {}

    async def deliver_input(
        self,
        session_id: str,
        body: SessionInput,
        *,
        reply_to: dict[str, Any] | None = None,
        input_id: str | None = None,
        **shaping: object,
    ) -> dict[str, Any]:
        assert input_id is not None
        self.bodies.append(body)
        self.input_ids.append(input_id)
        return {"input_id": input_id, "turn": len(self.bodies)}

    async def record_key_session_opened(self, agent: str, claim: RecordKeyClaim) -> str:
        return "s-1"

    async def find_input(self, input_id: str) -> None:
        return None

    async def until_input_ended(self, session_id: str, input_id: str) -> None:
        await park_until(self._ended.setdefault(input_id, asyncio.Event()))

    async def stop_input(self, session_id: str, input_id: str, superseded_by: str) -> None:
        self.stops.append((session_id, input_id, superseded_by))

    def end(self, index: int) -> None:
        self._ended.setdefault(self.input_ids[index], asyncio.Event()).set()

    def texts(self) -> list[str | None]:
        return [body.text for body in self.bodies]


@pytest.fixture
def session(conversations_env, monkeypatch) -> _Session:
    conversations_env.seed_route("line")
    monkeypatch.setenv("CONVERSATIONS_OVERLAP_CANCEL_POLL_SECONDS", "0.02")
    caps_module._CAPS_CACHE.clear()
    every_target_stands(monkeypatch)
    fake = _Session()
    for name in ("deliver_input", "record_key_session_opened", "find_input"):
        monkeypatch.setattr(hand_over_module, name, getattr(fake, name))
    for name in ("until_input_ended", "stop_input"):
        monkeypatch.setattr(session_turn_module, name, getattr(fake, name))
    return fake


def _route(monkeypatch, target_kind: str, policy: OverlapPolicy) -> ConversationRoute:
    route = _channel_route(target_kind=target_kind).model_copy(update={"overlap": policy})  # type: ignore[arg-type]
    if target_kind == "session":
        route = route.model_copy(update={"target_name": "s-1"})
    _wire(monkeypatch, FakeManager(route), FakeChannel())
    return route


async def _accept(text: str, pid: str, *, sender: str = _ADDR) -> str:
    return await intake_module.accept(
        "twilio", _OUR, sender, sender, text, pid, medium_message_id=None, reply_to_medium_message_id=None
    )


async def _delivered(session: _Session, count: int) -> None:
    await poll_until(lambda: len(session.bodies) >= count)


async def _posted_event() -> None:
    """Post :data:`_EVENT` to the address's thread on the ``line`` route."""
    await event_door_module.submit_event(
        "line",
        ConversationEventSubmission(event=_EVENT, wait_seconds=0, address=_ADDR),
        "svc-int",
        client_connected=_connected,
    )


@pytest.mark.parametrize("target_kind", ["session", "agent"])
async def test_the_next_message_waits_for_the_session_s_turn_and_its_record_leaves_intake_at_the_delivery(
    session, monkeypatch, target_kind
):
    _route(monkeypatch, target_kind, OverlapPolicy())

    first = await _accept("one", "P1")
    await _delivered(session, 1)
    await poll_until(lambda: record_is(first, DeliveryStatus.SILENT))
    await _accept("two", "P2")
    await asyncio.sleep(0.2)

    assert session.texts() == ["one"]
    session.end(0)
    await _delivered(session, 2)
    session.end(1)
    await _settle()
    assert session.texts() == ["one", "two"]


@pytest.mark.parametrize("target_kind", ["session", "agent"])
@pytest.mark.parametrize("deliver", ["all", "one"])
async def test_a_newer_message_stops_the_delivered_input_and_the_session_is_handed_it_once(
    session, monkeypatch, target_kind, deliver
):
    _route(monkeypatch, target_kind, OverlapPolicy(running="cancel", deliver=deliver))

    first = await _accept("one", "P1")
    await _delivered(session, 1)
    second = await _accept("two", "P2")
    await poll_until(lambda: bool(session.stops))

    assert session.stops == [("s-1", session.input_ids[0], second)]
    assert session.texts() == ["one"]
    session.end(0)
    await _delivered(session, 2)
    session.end(1)
    await _settle()
    assert session.texts() == ["one", "two"]
    record = await _store().get_record(first)
    assert record is not None
    assert (record.delivery_status, record.successor_id, record.target_kind) == (DeliveryStatus.SILENT, None, "session")


@pytest.mark.parametrize(("deliver", "texts"), [("all", ["one", "two\n\nthree"]), ("one", ["one", "three"])])
async def test_a_message_not_yet_delivered_is_gathered_into_the_newer_one_else_not_delivered(
    session, monkeypatch, deliver, texts
):
    _route(monkeypatch, "session", OverlapPolicy(running="cancel", deliver=deliver))

    await _accept("one", "P1")
    await _delivered(session, 1)
    second = await _accept("two", "P2")
    third = await _accept("three", "P3")
    await poll_until(lambda: bool(session.stops))
    session.end(0)
    await _delivered(session, 2)
    session.end(1)
    await _settle()

    assert session.texts() == texts
    if deliver == "one":
        record = await _store().get_record(second)
        assert record is not None
        assert (record.delivery_status, record.successor_id) == (DeliveryStatus.SUPERSEDED, third)
    else:
        record = await _store().get_record(third)
        assert record is not None
        assert (record.delivery_status, record.successor_id) == (DeliveryStatus.MERGED, second)


async def test_a_message_on_a_continue_route_stops_nothing(session, monkeypatch):
    _route(monkeypatch, "session", OverlapPolicy(deliver="all"))

    await _accept("one", "P1")
    await _delivered(session, 1)
    await _accept("two", "P2")
    await asyncio.sleep(0.2)
    session.end(0)
    await _delivered(session, 2)
    session.end(1)
    await _settle()

    assert session.stops == []
    assert session.texts() == ["one", "two"]


async def test_the_next_message_waits_for_a_session_s_turn_that_outlasts_the_sync_door_s_acquire_bound(
    session, monkeypatch
):
    monkeypatch.setenv("CONVERSATIONS_SYNC_DOOR_WAIT_SECONDS", "0.05")
    caps_module._CAPS_CACHE.clear()
    _route(monkeypatch, "session", OverlapPolicy())

    first = await _accept("one", "P1")
    await _delivered(session, 1)
    second = await _accept("two", "P2")
    await asyncio.sleep(0.3)

    assert session.texts() == ["one"]
    assert await record_is(second, DeliveryStatus.ACCEPTED)
    session.end(0)
    await _delivered(session, 2)
    session.end(1)
    await _settle()
    assert session.texts() == ["one", "two"]
    assert await record_is(first, DeliveryStatus.SILENT)


async def test_a_lost_delivering_worker_leaves_the_session_s_turn_running_and_the_next_message_queued_behind_it(
    session, monkeypatch
):
    _route(monkeypatch, "session", OverlapPolicy())

    first = await _accept("one", "P1")
    await _delivered(session, 1)
    await poll_until(lambda: record_is(first, DeliveryStatus.SILENT))
    for task in list(schedule_module._TURN_TASKS):
        task.cancel()
    await _accept("two", "P2")
    await _delivered(session, 2)

    assert session.texts() == ["one", "two"]
    assert session.stops == []
    record = await _store().get_record(first)
    assert record is not None
    assert (record.delivery_status, record.target_kind, record.reply_pending) == (
        DeliveryStatus.SILENT,
        "session",
        True,
    )
    session.end(0)
    session.end(1)
    await _settle()


def _linked_person(conversations_env, monkeypatch, target_kind: ConversationTargetKind, *addresses: str) -> None:
    """Link ``addresses`` of the ``line`` route as one person of the route's target, on a multichannel target."""
    target_name = "s-1" if target_kind == "session" else "echo"
    now = datetime.now(UTC)
    rows = [
        PersonAddress(door="channel:twilio", routes=["line"], our_identity=_OUR, address=address, linked_at=now)
        for address in addresses
    ]
    monkeypatch.setattr(persons_module, "client_ctx", client_ctx_yielding(conversations_env))
    conversations_env.seed_person(
        Person(person_id="p-1", target_kind=target_kind, target_name=target_name, created_at=now, addresses=rows)
    )
    conversations_env.seed_target_config(
        TargetConversationConfig(target_kind=target_kind, target_name=target_name, multichannel=True)
    )


@pytest.mark.parametrize("target_kind", ["session", "agent"])
async def test_a_linked_person_s_newer_message_from_another_address_stops_the_delivered_input(
    session, conversations_env, monkeypatch, target_kind
):
    _route(monkeypatch, target_kind, OverlapPolicy(running="cancel"))
    other = "+15550003333"
    _linked_person(conversations_env, monkeypatch, target_kind, _ADDR, other)

    await _accept("one", "P1")
    await _delivered(session, 1)
    second = await _accept("two", "P2", sender=other)
    await poll_until(lambda: bool(session.stops))

    assert session.stops == [("s-1", session.input_ids[0], second)]
    session.end(0)
    await _delivered(session, 2)
    session.end(1)
    await _settle()
    assert session.texts() == ["one", "two"]


@pytest.mark.parametrize("target_kind", ["session", "agent"])
async def test_a_structured_event_on_a_cancel_route_stops_the_delivered_message_s_input_never(
    session, monkeypatch, target_kind
):
    _route(monkeypatch, target_kind, OverlapPolicy(running="cancel"))

    await _accept("one", "P1")
    await _delivered(session, 1)
    await _posted_event()
    await asyncio.sleep(0.2)

    assert session.stops == []
    session.end(0)
    await _delivered(session, 2)
    session.end(1)
    await _settle()
    assert session.texts() == ["one", _EVENT_TEXT]
    assert session.stops == []


@pytest.mark.parametrize("target_kind", ["session", "agent"])
async def test_a_newer_message_on_a_cancel_route_never_stops_a_structured_event_s_input(
    session, monkeypatch, target_kind
):
    _route(monkeypatch, target_kind, OverlapPolicy(running="cancel"))

    await _accept("one", "P1")
    await _delivered(session, 1)
    session.end(0)
    await _posted_event()
    await _delivered(session, 2)
    await _accept("two", "P2")
    await asyncio.sleep(0.2)

    assert session.stops == []
    session.end(1)
    await _delivered(session, 3)
    session.end(2)
    await _settle()
    assert session.texts() == ["one", _EVENT_TEXT, "two"]
    assert session.stops == []
