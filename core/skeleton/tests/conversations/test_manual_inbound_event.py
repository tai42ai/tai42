"""The ``conversations_inbound_manual`` platform event of a message and of an event.

A thread in manual mode emits it once for each inbound it accepts, at the accept, on every door and for every target
kind, carrying the inbound as stored; one accepted in agent mode whose turn is suppressed is emitted at that turn. A
pairing and a shed message emit nothing. No emit changes, delays or ends a turn. An answer's event is tested with the
answer's own record.
"""

from __future__ import annotations

import asyncio
import functools
import logging
from collections.abc import Iterator
from typing import Any

import pytest
from tai42_contract.channels import MessageReactionIn
from tai42_contract.conversations import AnswerPart, OverlapPolicy
from tai42_contract.interactions import MEDIA_ROUTE_PREFIX, LocationElement, MediaItem, MediaKind
from tai42_kit.time_testing import WAIT_TIMEOUT_S, in_virtual_time, poll_until

from tai42_skeleton.conversations import caps as caps_module
from tai42_skeleton.conversations import manual_inbound
from tai42_skeleton.conversations.manual_inbound import MANUAL_INBOUND_EVENT_TOPIC
from tai42_skeleton.conversations.mode_store import ConversationModeStore
from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus
from tai42_skeleton.conversations.persons import PairingTarget
from tai42_skeleton.conversations.thread_ids import person_thread_id, route_thread_id
from tai42_skeleton.conversations.turn import session_turn as session_turn_module
from tai42_skeleton.conversations.turn import target as target_module
from tai42_skeleton.conversations.turn.api_door import submit_api_message
from tai42_skeleton.conversations.turn.event_door import accept_reaction, submit_event
from tai42_skeleton.conversations.turn.failed_turn import TURN_FAILED_EVENT_TOPIC
from tai42_skeleton.conversations.turn.intake import accept
from tai42_skeleton.conversations.turn.record import _new_record
from tai42_skeleton.conversations.turn.redrive import redrive_accepted
from tai42_skeleton.hooks import manager_reach
from tai42_skeleton.hooks.runs.models import OwnedRecordName

from .._fakes.hooks_manager import FailingHooksManager, HoldingHooksManager
from .conftest import (
    BlockingTool,
    FakeChannel,
    FakeManager,
    _all_record_ids,
    _api_route,
    _channel_route,
    _connected,
    _mode_store,
    _settle,
    _store,
    _wire,
    lapse_intake_lease,
    record_is,
    serve_tool,
)
from .failing_turns import event_submission
from .pairing_harness import seed_linked_person, seed_target_config

_ADDRESS = "+15550002222"
_THREAD = "bridge:line:+15550002222"
_PHOTO = MediaItem(kind=MediaKind.IMAGE, url=f"{MEDIA_ROUTE_PREFIX}{'p' * 43}", caption="the broken part")
_PLACE = LocationElement(latitude=1.5, longitude=2.5, name="Gate 4")


async def _accept(text: str = "help", pid: str = "PID1", **carried: Any) -> str:
    return await accept(
        "twilio",
        "+15550001111",
        _ADDRESS,
        _ADDRESS,
        text,
        pid,
        medium_message_id=carried.pop("medium_message_id", None),
        reply_to_medium_message_id=carried.pop("reply_to_medium_message_id", None),
        **carried,
    )


async def _record(message_id: str) -> ConversationRecord:
    record = await _store().get_record(message_id)
    assert record is not None
    return record


async def _set_mode(mode: str) -> None:
    await _mode_store().set_mode(_THREAD, mode)


def _channel_place(message_id: str, **update: Any) -> dict[str, Any]:
    return {
        "message_id": message_id,
        "thread_id": _THREAD,
        "person_id": None,
        "route_name": "line",
        "door": "channel:twilio",
        "channel": "twilio",
        "our_identity": "+15550001111",
        "client_address": _ADDRESS,
        "target_kind": "tool",
        "target_name": "echo",
        **update,
    }


def test_the_topic_name_is_the_documented_one():
    assert MANUAL_INBOUND_EVENT_TOPIC == "conversations_inbound_manual"


async def test_a_message_accepted_in_manual_mode_whose_turn_is_manual_is_told_once(
    conversations_env, monkeypatch, hooks
):
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route(initial_mode="manual", target_kind="tool")), channel)

    message_id = await _accept()
    await _settle()

    record = await _record(message_id)
    assert hooks.manual() == [
        _channel_place(
            message_id,
            inbound_kind="message",
            message="help",
            accepted_at=record.created_at,
        )
    ]
    assert [e.about for e in hooks.events if e.topic == MANUAL_INBOUND_EVENT_TOPIC] == [
        OwnedRecordName("routes", "line")
    ]
    assert record.delivery_status is DeliveryStatus.SILENT
    assert record.target_action == "none"
    assert channel.sends == []


@pytest.mark.parametrize("target_kind", ["agent", "session"])
async def test_a_suppressed_message_of_a_session_target_emits_the_event_and_delivers_no_input(
    target_kind, conversations_env, monkeypatch, hooks
):
    async def _never_delivered(*args, **kwargs):
        raise AssertionError("a suppressed turn delivers no input")

    monkeypatch.setattr(session_turn_module, "_run_session_turn", _never_delivered)
    _wire(monkeypatch, FakeManager(_channel_route(initial_mode="manual", target_kind=target_kind)), FakeChannel())

    message_id = await _accept()
    await _settle()

    [payload] = hooks.manual()
    assert (payload["message_id"], payload["target_kind"]) == (message_id, target_kind)
    assert (await _record(message_id)).delivery_status is DeliveryStatus.SILENT


async def test_a_suppressed_api_message_emits_the_event_and_its_caller_gets_the_silent_marker(
    conversations_env, monkeypatch, hooks
):
    _wire(monkeypatch, FakeManager(_api_route(initial_mode="manual", target_kind="tool")))

    result = await submit_api_message(
        "chat", "u1", "help", "caller-1", wait_seconds=WAIT_TIMEOUT_S, client_connected=_connected
    )
    await _settle()

    assert result.answer is not None
    assert result.answer.status == "silent"
    [payload] = hooks.manual()
    assert payload["message_id"] == result.message_id
    assert (payload["door"], payload["channel"], payload["our_identity"]) == ("api:conversations-messages", None, None)
    assert payload["message"] == "help"


async def test_the_payload_is_the_record_as_stored(conversations_env, monkeypatch, hooks):
    conversations_env.seed_route("line")
    seed_target_config(conversations_env, target_name="echo")
    seed_linked_person(
        conversations_env, PairingTarget(target_kind="tool", target_name="echo"), "p-1", _ADDRESS, "+15550003333"
    )
    _wire(monkeypatch, FakeManager(_channel_route(initial_mode="manual", target_kind="tool")), FakeChannel())
    carried: dict[str, Any] = {
        "params": {"origin": "ad-7"},
        "form": {"size": 3},
        "form_tag": "sizes",
        "attachments": [_PHOTO],
        "location": _PLACE,
    }

    quoted = await _accept("the first", "PID1", medium_message_id="M-1")
    message_id = await _accept("help", "PID2", medium_message_id="M-2", reply_to_medium_message_id="M-1", **carried)
    await _settle()

    _, payload = hooks.manual()
    record = await _record(message_id)
    assert payload == _channel_place(
        message_id,
        thread_id=person_thread_id("p-1"),
        person_id="p-1",
        inbound_kind="message",
        message="help",
        accepted_at=record.created_at,
        reply_to={"message_id": "M-1", "status": "found", "text": "the first"},
        **{
            **carried,
            "attachments": [_PHOTO.model_dump(mode="json")],
            "location": _PLACE.model_dump(mode="json"),
        },
    )
    assert quoted != message_id


async def test_a_suppressed_event_and_a_suppressed_reaction_emit_their_structured_event(
    conversations_env, monkeypatch, hooks
):
    conversations_env.seed_route("line")
    _wire(monkeypatch, FakeManager(_channel_route(initial_mode="manual", target_kind="tool")), FakeChannel())
    await _accept(medium_message_id="M-1")
    await _settle()

    result = await submit_event("line", event_submission(address=_ADDRESS), "svc-int", client_connected=_connected)
    await _settle()
    await accept_reaction(
        "twilio",
        "+15550001111",
        _ADDRESS,
        _ADDRESS,
        MessageReactionIn(event_id="react-1", emoji="👍", removed=False, participant="alice", medium_message_id="M-1"),
    )
    await _settle()

    _, event, reaction = hooks.manual()
    assert event == _channel_place(
        result.message_id,
        inbound_kind="event",
        accepted_at=(await _record(result.message_id)).created_at,
        message=None,
        event={"id": "evt-1", "kind": "provider.update", "payload": {}},
    )
    assert (reaction["inbound_kind"], reaction["message"]) == ("event", None)
    assert reaction["event"] == {
        "id": "react-1",
        "kind": "reaction",
        "payload": {
            "emoji": "👍",
            "removed": False,
            "participant": "alice",
            "message": {"message_id": "M-1", "status": "found", "text": "help"},
        },
    }


@pytest.mark.parametrize("target_kind", ["tool", "session"])
@in_virtual_time
async def test_each_message_is_told_at_its_accept_under_running_cancel_deliver_one(
    target_kind, conversations_env, monkeypatch, hooks
):
    conversations_env.seed_route("line")
    policy = OverlapPolicy(running="cancel", deliver="one", settle_seconds=2)
    route = _channel_route(initial_mode="manual", target_kind=target_kind, overlap=policy)
    _wire(monkeypatch, FakeManager(route), FakeChannel())

    first = await _accept("my address is 5 Elm St", "P1")
    await asyncio.sleep(0.5)
    second = await _accept("thanks", "P2")
    await asyncio.sleep(0.1)

    told = sorted(hooks.manual(), key=lambda payload: payload["accepted_at"])
    assert [(p["message_id"], p["message"]) for p in told] == [(first, "my address is 5 Elm St"), (second, "thanks")]
    assert await record_is(second, DeliveryStatus.ACCEPTED)
    await _settle()
    assert len(hooks.manual()) == 2


@in_virtual_time
async def test_a_gathered_batch_tells_each_message_at_its_accept(conversations_env, monkeypatch, hooks):
    conversations_env.seed_route("line")
    policy = OverlapPolicy(deliver="all", settle_seconds=1)
    _wire(
        monkeypatch,
        FakeManager(_channel_route(initial_mode="manual", target_kind="tool", overlap=policy)),
        FakeChannel(),
    )

    ids = []
    for text, files in (("one", None), ("two", [_PHOTO]), ("three", None)):
        ids.append(await _accept(text, f"P-{text}", attachments=files))
        await asyncio.sleep(0.2)

    told = hooks.manual()
    assert [(p["message_id"], p["message"]) for p in told] == list(zip(ids, ("one", "two", "three"), strict=True))
    assert [p.get("attachments") for p in told] == [None, [_PHOTO.model_dump(mode="json")], None]
    await _settle()
    assert len(hooks.manual()) == 3
    assert [(await _record(i)).delivery_status for i in ids] == [
        DeliveryStatus.SILENT,
        DeliveryStatus.MERGED,
        DeliveryStatus.MERGED,
    ]


@pytest.fixture
async def busy(conversations_env, monkeypatch) -> BlockingTool:
    """The thread, in agent mode, with a turn of the message ``one`` running until the tool is released."""
    conversations_env.seed_route("line")
    tool = BlockingTool()
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="tool")), FakeChannel())
    serve_tool(monkeypatch, tool)
    await _accept("one", "P1")
    await asyncio.wait_for(tool.entered.wait(), WAIT_TIMEOUT_S)
    return tool


async def test_a_message_accepted_while_a_turn_runs_is_told_before_that_turn_ends(busy, hooks):
    await _set_mode("manual")
    message_id = await _accept("two", "P2")
    for _ in range(20):
        await asyncio.sleep(0)

    told = [payload["message_id"] for payload in hooks.manual()]
    busy.release.set()
    await _settle()

    assert told == [message_id]
    assert busy.calls == ["one"]
    assert len(hooks.manual()) == 1


@pytest.mark.parametrize("door", ["api", "event"])
async def test_what_the_api_or_the_event_door_accepts_while_a_turn_runs_is_told_before_that_turn_ends(
    door, conversations_env, monkeypatch, hooks
):
    opens, enter, thread_id = {
        "api": (_by_api, _by_api, route_thread_id("chat", "caller-1/u1")),
        "event": (_by_channel, _by_event, _THREAD),
    }[door]
    conversations_env.seed_route("line")
    conversations_env.seed_route("chat")
    tool = BlockingTool()
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="tool"), _api_route(target_kind="tool")), FakeChannel())
    serve_tool(monkeypatch, tool)
    running = asyncio.create_task(opens(1))
    await asyncio.wait_for(tool.entered.wait(), WAIT_TIMEOUT_S)
    await _mode_store().set_mode(thread_id, "manual")

    second = asyncio.create_task(enter(2))

    async def accepted() -> bool:
        return len(await _all_record_ids(_store())) == 2

    await poll_until(accepted)
    for _ in range(20):
        await asyncio.sleep(0)
    told = [payload["thread_id"] for payload in hooks.manual()]
    tool.release.set()
    await asyncio.gather(running, second)
    await _settle()

    assert told == [thread_id]
    assert len(tool.calls) == 1
    assert len(hooks.manual()) == 1


async def test_a_manual_turn_tells_every_message_of_its_batch_accepted_in_agent_mode(
    conversations_env, monkeypatch, hooks
):
    conversations_env.seed_route("line")
    tool = BlockingTool()
    route = _channel_route(target_kind="tool", overlap=OverlapPolicy(deliver="all"))
    _wire(monkeypatch, FakeManager(route), FakeChannel())
    serve_tool(monkeypatch, tool)
    await _accept("one", "P1")
    await asyncio.wait_for(tool.entered.wait(), WAIT_TIMEOUT_S)
    ids = [await _accept(text, f"P-{text}") for text in ("two", "three", "four")]
    await _set_mode("manual")
    assert hooks.manual() == []
    tool.release.set()
    await _settle()

    assert [(p["message_id"], p["message"]) for p in hooks.manual()] == list(
        zip(ids, ("two", "three", "four"), strict=True)
    )
    assert [(await _record(i)).delivery_status for i in ids] == [
        DeliveryStatus.SILENT,
        DeliveryStatus.MERGED,
        DeliveryStatus.MERGED,
    ]
    assert tool.calls == ["one"]


async def test_a_message_accepted_in_agent_mode_whose_turn_runs_in_manual_mode_is_told_at_the_turn(busy, hooks):
    message_id = await _accept("two", "P2")
    await _set_mode("manual")
    assert hooks.manual() == []
    busy.release.set()
    await _settle()

    assert [payload["message_id"] for payload in hooks.manual()] == [message_id]
    assert await record_is(message_id, DeliveryStatus.SILENT)
    assert busy.calls == ["one"]


async def test_a_message_accepted_in_manual_mode_is_told_once_and_answered_when_the_thread_is_back_in_agent_mode(
    busy, hooks
):
    await _set_mode("manual")
    message_id = await _accept("two", "P2")
    await _set_mode("agent")
    busy.release.set()
    await _settle()

    assert [payload["message_id"] for payload in hooks.manual()] == [message_id]
    assert busy.calls == ["one", "two"]


async def test_an_overtaken_message_accepted_in_agent_mode_is_told_at_the_turn_that_carries_it(
    conversations_env, monkeypatch, hooks
):
    monkeypatch.setenv("CONVERSATIONS_OVERLAP_CANCEL_POLL_SECONDS", "0.02")
    conversations_env.seed_route("line")
    tool = BlockingTool()
    policy = OverlapPolicy(running="cancel", deliver="all")
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="tool", overlap=policy)), FakeChannel())
    serve_tool(monkeypatch, tool)

    overtaken = await _accept("one", "P1")
    await asyncio.wait_for(tool.entered.wait(), WAIT_TIMEOUT_S)
    await _set_mode("manual")
    message_id = await _accept("two", "P2")
    await poll_until(lambda: record_is(overtaken, DeliveryStatus.SUPERSEDED))
    await _settle()

    told = sorted(hooks.manual(), key=lambda payload: payload["accepted_at"])
    assert [(p["message_id"], p["message"]) for p in told] == [(overtaken, "one"), (message_id, "two")]


async def test_a_redelivered_webhook_is_told_once(conversations_env, monkeypatch, hooks):
    _wire(monkeypatch, FakeManager(_channel_route(initial_mode="manual", target_kind="tool")), FakeChannel())

    message_id = await _accept()
    assert await _accept() == message_id
    await _settle()

    assert [payload["message_id"] for payload in hooks.manual()] == [message_id]


async def test_a_shed_message_is_not_told(conversations_env, monkeypatch, hooks):
    route = _channel_route(initial_mode="manual", target_kind="tool", turns_per_hour_override=1)
    _wire(monkeypatch, FakeManager(route), FakeChannel())

    message_id = await _accept("one", "P1")
    shed = await _accept("two", "P2")
    await _settle()

    assert [payload["message_id"] for payload in hooks.manual()] == [message_id]
    assert (await _record(shed)).inbound_mode is None


async def test_a_record_stores_the_mode_it_was_accepted_under(busy):
    agent = await _accept("two", "P2")
    await _set_mode("manual")
    manual = await _accept("three", "P3")
    busy.release.set()
    await _settle()

    records = [await _record(message_id) for message_id in (agent, manual)]
    assert [record.view()["inbound_mode"] for record in records] == ["agent", "manual"]
    assert not any("inbound_mode" in record.caller_view() for record in records)


def test_a_record_that_is_no_accepted_inbound_stores_no_mode():
    line = _new_record(
        route=_channel_route(),
        message_id="op-1",
        thread_id=_THREAD,
        client_address=_ADDRESS,
        caller_principal="operator",
        provider_message_id=None,
        delivery_status=DeliveryStatus.PENDING_DELIVERY,
        inbound_text="",
        answer_status="answered",
        answer="on it",
        answer_parts=[AnswerPart(message="on it")],
        origin="operator",
    )

    assert line.view()["inbound_mode"] is None


async def test_a_crash_before_the_fire_leaves_the_inbound_to_the_failed_turn_event(
    conversations_env, monkeypatch, hooks
):
    _wire(monkeypatch, FakeManager(_channel_route(initial_mode="manual", target_kind="tool")), FakeChannel())
    standing = asyncio.all_tasks()
    message_id = await _accept()
    for task in asyncio.all_tasks() - standing:
        task.cancel()
    await _settle()
    assert await record_is(message_id, DeliveryStatus.ACCEPTED)

    await lapse_intake_lease(conversations_env, message_id)
    await redrive_accepted()
    await _settle()

    assert hooks.manual() == []
    failed = [event.payload for event in hooks.events if event.topic == TURN_FAILED_EVENT_TOPIC]
    assert [payload["message_id"] for payload in failed] == [message_id]


# -- a failed mode read, and a fire that hangs or raises ------------------------------------------


async def _by_channel(n: int) -> None:
    await _accept("help", f"P-{n}")


async def _by_api(n: int) -> None:
    await submit_api_message("chat", "u1", "help", "caller-1", wait_seconds=WAIT_TIMEOUT_S, client_connected=_connected)


async def _by_event(n: int) -> None:
    event = event_submission(address=_ADDRESS, event_id=f"evt-{n}")
    await submit_event("line", event, "svc-int", client_connected=_connected)


@pytest.mark.parametrize("enter", [_by_channel, _by_api, _by_event])
async def test_a_failed_mode_read_at_the_door_refuses_the_message_and_takes_no_slot(
    enter, conversations_env, monkeypatch, hooks
):
    monkeypatch.setenv("CONVERSATIONS_THREAD_QUEUE_DEPTH", "2")
    caps_module._CAPS_CACHE.clear()
    conversations_env.seed_route("line")
    conversations_env.seed_route("chat")
    _wire(
        monkeypatch,
        FakeManager(
            _channel_route(initial_mode="manual", target_kind="tool"),
            _api_route(initial_mode="manual", target_kind="tool"),
        ),
        FakeChannel(),
    )
    await _accept("opens the thread", "P-open")
    await _settle()
    written = await _all_record_ids(_store())

    async def unreachable(self, thread_id: str):
        raise ConnectionError("conversations store unreachable")

    with monkeypatch.context() as down:
        down.setattr(ConversationModeStore, "get_mode", unreachable)
        for n in range(2):
            with pytest.raises(ConnectionError, match="conversations store unreachable"):
                await enter(n)
    assert await _all_record_ids(_store()) == written
    assert caps_module.get_turn_caps()._thread_waiters == {}

    await enter(2)
    await _settle()
    assert len(await _all_record_ids(_store())) == len(written) + 1


@pytest.fixture
def held(monkeypatch) -> Iterator[HoldingHooksManager]:
    """A hooks manager holding the first manual-mode inbound's emit until the test releases it."""
    manager = HoldingHooksManager()
    monkeypatch.setattr(manager_reach, "_hooks_manager_reader", lambda: manager)
    yield manager
    manager.release.set()


async def test_the_fire_holds_neither_the_thread_s_order_nor_the_turn(conversations_env, monkeypatch, held):
    _wire(monkeypatch, FakeManager(_channel_route(initial_mode="manual", target_kind="tool")), FakeChannel())
    ran: list[str] = []
    target_outcome = target_module._target_outcome

    async def recorded(route, intake, *args, **kwargs):
        ran.append(intake.message_id)
        return await target_outcome(route, intake, *args, **kwargs)

    monkeypatch.setattr(target_module, "_target_outcome", recorded)

    ids = [await _accept("one", "P1"), await _accept("two", "P2")]
    for message_id in ids:
        await poll_until(functools.partial(record_is, message_id, DeliveryStatus.SILENT))

    assert not held.release.is_set()
    assert ran == ids
    assert [payload["message_id"] for payload in held.manual()] == ids
    held.release.set()
    await _settle()


async def test_a_fire_at_the_turn_holds_neither_the_turn_nor_the_next_one(busy, held):
    ids = [await _accept("two", "P2"), await _accept("three", "P3")]
    await _set_mode("manual")
    busy.release.set()
    for message_id in ids:
        await poll_until(functools.partial(record_is, message_id, DeliveryStatus.SILENT))

    assert not held.release.is_set()
    assert [payload["message_id"] for payload in held.manual()] == ids
    held.release.set()
    await _settle()


async def test_a_newer_message_cancels_no_fire_of_a_suppressed_turn_and_tells_nothing_twice(
    conversations_env, monkeypatch, held
):
    monkeypatch.setenv("CONVERSATIONS_OVERLAP_CANCEL_POLL_SECONDS", "0.02")
    conversations_env.seed_route("line")
    policy = OverlapPolicy(running="cancel", deliver="all", settle_seconds=1)
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="tool", overlap=policy)), FakeChannel())

    ids = [await _accept("one", "P1")]
    await _set_mode("manual")
    await poll_until(lambda: bool(held.manual()))
    ids.append(await _accept("two", "P2"))
    await poll_until(lambda: record_is(ids[1], DeliveryStatus.SILENT))

    assert await record_is(ids[0], DeliveryStatus.SILENT)
    held.release.set()
    await _settle()
    assert [payload["message_id"] for payload in held.manual()] == ids


@pytest.mark.parametrize("accepted_in", ["manual", "agent"])
async def test_a_fire_that_raises_is_logged_and_its_turn_lands_silent(accepted_in, busy, hooks, monkeypatch, caplog):
    def broken(route, record):
        raise ValueError("unreadable record")

    monkeypatch.setattr(manual_inbound, "manual_inbound_payload", broken)
    await _set_mode(accepted_in)
    message_id = await _accept("two", "P2")
    await _set_mode("manual")
    busy.release.set()
    await _settle()

    assert await record_is(message_id, DeliveryStatus.SILENT)
    assert hooks.manual() == []
    [logged] = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert logged.getMessage() == f"conversations: the manual-mode event of {message_id} was not fired"
    assert logged.exc_info is not None
    assert "unreadable record" in str(logged.exc_info[1])


async def test_a_pairing_message_is_not_told(conversations_env, monkeypatch, hooks):
    seed_target_config(conversations_env, target_name="echo")
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route(initial_mode="manual", target_kind="tool")), channel)

    await _accept("/link")
    await _settle()

    assert len(channel.sends) == 1
    assert hooks.manual() == []


async def test_a_first_contact_greeting_still_goes_out_beside_the_event(conversations_env, monkeypatch, hooks):
    seed_target_config(conversations_env, target_name="echo", greeting_template="Welcome!")
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route(initial_mode="manual", target_kind="tool")), channel)

    message_id = await _accept()
    await _settle()

    assert [payload["message_id"] for payload in hooks.manual()] == [message_id]
    assert [sent.message for sent in channel.sends] == ["Welcome!"]
    assert (await _record(message_id)).answer == "Welcome!"


async def test_a_failed_emit_is_logged_and_the_turn_still_lands_silent(conversations_env, monkeypatch, caplog):
    failing = FailingHooksManager()
    monkeypatch.setattr(manager_reach, "_hooks_manager_reader", lambda: failing)
    _wire(monkeypatch, FakeManager(_channel_route(initial_mode="manual", target_kind="tool")), FakeChannel())

    message_id = await _accept()
    await _settle()

    assert (await _record(message_id)).delivery_status is DeliveryStatus.SILENT
    assert [m.getMessage() for m in caplog.records if MANUAL_INBOUND_EVENT_TOPIC in m.getMessage()] == [
        f"failed to emit 'conversations_inbound_manual' for the inbound {message_id} on route 'line'"
    ]
