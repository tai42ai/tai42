"""The overlap chokepoint: the per-route policy every message turn passes at turn start.

The four :class:`OverlapPolicy` combinations across the three scenarios (no turn running, one
running, a burst of three), the settle window, the cancel marker and its watcher, the carried
payload, the ambient turn ref, a yielded tool, and the per-door outcomes — proven with the
turn-test harness's fakes on the channel and API doors.
"""

from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager
from typing import Any, cast

import pytest
from tai42_contract.conversations import (
    ChannelConversationRoute,
    ConversationRoute,
    ConversationRouteBody,
    ConversationTurnRef,
    OverlapPolicy,
    TurnSupersededError,
    current_conversation_turn,
)
from tai42_contract.interactions import MEDIA_ROUTE_PREFIX, MediaItem, MediaKind
from tai42_contract.sessions import SessionInput
from tai42_contract.template import TemplatedText
from tai42_kit.time_testing import WAIT_TIMEOUT_S, in_virtual_time, park_until, poll_until

from tai42_skeleton.conversations import caps as caps_module
from tai42_skeleton.conversations import delivery_api as delivery_api_module
from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus
from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.conversations.turn import api_door as api_door_module
from tai42_skeleton.conversations.turn import event_door as event_door_module
from tai42_skeleton.conversations.turn import intake as intake_module
from tai42_skeleton.conversations.turn import overlap as overlap_module
from tai42_skeleton.conversations.turn import record as record_module
from tai42_skeleton.conversations.turn import redrive as redrive_module
from tai42_skeleton.conversations.turn import schedule as schedule_module
from tai42_skeleton.conversations.turn.outcome import _SilentOutcome
from tai42_skeleton.conversations.turn.payload import turn_payload
from tai42_skeleton.conversations.turn_handing import TurnHanding

from .conftest import (
    NO_REPLY_WINDOW,
    NO_UNSEEN,
    BlockingTool,
    DeclaresNoRunKind,
    EchoTool,
    FakeChannel,
    FakeManager,
    _connected,
    _intake_lease_expiry,
    _settle,
    _store,
    _wire,
    _wire_tool,
    create_record,
    echo,
    record_is,
    serve_tool,
)
from .pairing_harness import ASSISTANT_TARGET, mint_via_link, pairing_channel_route, person_store, seed_target_config
from .session_delivery import every_target_stands

_OUR = "+15550001111"
_ADDR = "+15550002222"


# -- route builders carrying an overlap policy -------------------------------


def _echo_route(policy: OverlapPolicy, *, door: str = "channel:twilio", route_name: str = "line") -> ConversationRoute:
    kwargs: dict = {
        "route_name": route_name,
        "door": door,
        "target_kind": "tool",
        "target_name": "echo",
        "runs_as": "svc",
        "runs_as_fingerprint": "fp-1",
        "overlap": policy,
    }
    if door.startswith("channel:"):
        kwargs |= {"our_identity": _OUR}
    else:
        kwargs |= {"callback_url": "https://cb.example/x", "callback_secret": "sec-1"}
    return ConversationRouteBody.model_validate({"owner": "deployment", **kwargs}).root


def _tool_route(
    policy: OverlapPolicy, *, start_expr: str | None = None, route_name: str = "tool-line"
) -> ConversationRoute:
    return ChannelConversationRoute(
        owner="svc",
        route_name=route_name,
        door="channel:twilio",
        target_kind="tool",
        target_name="echo-tool",
        start_expr=TemplatedText(content=start_expr) if start_expr is not None else None,
        runs_as="svc",
        our_identity=_OUR,
        runs_as_fingerprint="fp-1",
        overlap=policy,
    )


async def _accept(text: str, pid: str) -> str:
    return await intake_module.accept(
        "twilio", _OUR, _ADDR, _ADDR, text, pid, medium_message_id=None, reply_to_medium_message_id=None
    )


def _gate_cancel_marker_reads(monkeypatch) -> asyncio.Event:
    """Hold the cancel watcher's marker reads until the returned event is set.

    The watcher polls the shared cancel marker every poll interval; holding each read until the
    whole burst has been accepted makes the first observed marker name the newest accepted
    message. A scenario whose outcome depends on the burst being accepted before the watcher
    observes the marker is thereby deterministic, without altering what the watcher decides.
    """
    gate = asyncio.Event()
    real = overlap_module._read_cancel_marker

    async def _gated(settings: ConversationsSettings, key: str) -> overlap_module._CancelMarker | None:
        await park_until(gate)
        return await real(settings, key)

    monkeypatch.setattr(overlap_module, "_read_cancel_marker", _gated)
    return gate


@pytest.fixture(autouse=True)
def _seed_routes(conversations_env):
    """Plant the routing rows the record create checks before writing a thread's indexes, so the
    gather/superseded reads over the thread index see the accepted messages (a real route create
    plants the same row)."""
    for name in ("line", "tool-line", "chat"):
        conversations_env.seed_route(name)
    return conversations_env


async def _record(message_id: str) -> ConversationRecord:
    record = await _store().get_record(message_id)
    assert record is not None
    return record


# -- the four combinations, one turn already running --------------------------


async def test_continue_one_runs_each_message_as_its_own_turn(conversations_env, monkeypatch):
    # The default: three messages, three answered turns, one turn per message with the payload
    # unchanged.
    agent = EchoTool()
    _wire(monkeypatch, FakeManager(_echo_route(OverlapPolicy())), FakeChannel())
    serve_tool(monkeypatch, agent)

    ids = [await _accept(t, f"P{t}") for t in ("one", "two", "three")]
    await _settle()

    records = [await _record(i) for i in ids]
    assert [r.answer_status for r in records] == ["answered", "answered", "answered"]
    assert [r.answer for r in records] == ["echo: one", "echo: two", "echo: three"]


async def test_continue_all_carries_the_burst_after_the_running_turn(conversations_env, monkeypatch):
    # continue + all: message 1 runs alone; 2 and 3 ride ONE later turn as its whole text.
    agent = BlockingTool()
    _wire(monkeypatch, FakeManager(_echo_route(OverlapPolicy(deliver="all"))), FakeChannel())
    serve_tool(monkeypatch, agent)

    id1 = await _accept("one", "P1")
    await asyncio.wait_for(agent.entered.wait(), WAIT_TIMEOUT_S)  # turn 1 is running
    id2 = await _accept("two", "P2")
    id3 = await _accept("three", "P3")
    agent.release.set()
    await _settle()

    r1, r2, r3 = await _record(id1), await _record(id2), await _record(id3)
    assert r1.answer == "echo: one"
    # 2 is the lead of the second turn; 3 is merged into it and its text rides the whole turn.
    assert r2.answer_status == "answered"
    assert r2.answer == "echo: two\n\nthree"
    assert r3.delivery_status is DeliveryStatus.MERGED
    assert r3.successor_id == id2
    assert agent.calls == ["one", "two\n\nthree"]


async def test_cancel_one_supersedes_the_running_and_middle_messages(conversations_env, monkeypatch):
    # cancel + one: 1 cancelled, 2 superseded, one turn with 3.
    monkeypatch.setenv("CONVERSATIONS_OVERLAP_CANCEL_POLL_SECONDS", "0.02")
    caps_module._CAPS_CACHE.clear()
    agent = BlockingTool()
    _wire(monkeypatch, FakeManager(_echo_route(OverlapPolicy(running="cancel"))), FakeChannel())
    serve_tool(monkeypatch, agent)
    gate = _gate_cancel_marker_reads(monkeypatch)

    id1 = await _accept("one", "P1")
    await asyncio.wait_for(agent.entered.wait(), WAIT_TIMEOUT_S)
    id2 = await _accept("two", "P2")
    id3 = await _accept("three", "P3")
    gate.set()  # the whole burst is accepted; the first marker the watcher reads names id3

    async def _two_superseded() -> bool:
        r1, r2 = await _record(id1), await _record(id2)
        return r1.delivery_status is DeliveryStatus.SUPERSEDED and r2.delivery_status is DeliveryStatus.SUPERSEDED

    await poll_until(_two_superseded)
    agent.release.set()
    await _settle()

    r1, r2, r3 = await _record(id1), await _record(id2), await _record(id3)
    assert r1.delivery_status is DeliveryStatus.SUPERSEDED
    assert r1.successor_id == id3
    assert r2.delivery_status is DeliveryStatus.SUPERSEDED
    assert r2.successor_id == id3
    assert r3.answer == "echo: three"


async def test_cancel_one_hands_the_stopped_message_to_the_next_turn_as_a_user_line_once(
    conversations_env, monkeypatch
):
    monkeypatch.setenv("CONVERSATIONS_OVERLAP_CANCEL_POLL_SECONDS", "0.02")
    caps_module._CAPS_CACHE.clear()
    conversations_env.seed_route("tool-line")
    entered = asyncio.Event()

    async def _held_first(kwargs: dict) -> str:
        if kwargs["message"] == "one":
            entered.set()
            await park_until(asyncio.Event())
        return f"echo: {kwargs['message']}"

    _wire(monkeypatch, FakeManager(_tool_route(OverlapPolicy(running="cancel"), start_expr=".")), FakeChannel())
    tools = _wire_tool(monkeypatch, _held_first)

    stopped = await _accept("one", "P1")
    await asyncio.wait_for(entered.wait(), WAIT_TIMEOUT_S)
    await _accept("two", "P2")
    await poll_until(lambda: record_is(stopped, DeliveryStatus.SUPERSEDED))
    await _settle()
    await _accept("three", "P3")
    await _settle()

    def _user_lines(call: dict) -> list[str]:
        return [line["content"] for line in call["arguments"]["turn"]["lines"] if line["role"] == "user"]

    assert [call["arguments"]["message"] for call in tools.calls] == ["one", "two", "three"]
    assert _user_lines(tools.calls[1]) == ["one"]
    assert "one" not in _user_lines(tools.calls[2])


async def test_cancel_all_carries_the_cancelled_message_in_superseded(conversations_env, monkeypatch):
    # cancel + all: 1 cancelled, one turn carrying 2 and 3 with 1's text in the whole turn.
    monkeypatch.setenv("CONVERSATIONS_OVERLAP_CANCEL_POLL_SECONDS", "0.02")
    caps_module._CAPS_CACHE.clear()
    agent = BlockingTool()
    _wire(monkeypatch, FakeManager(_echo_route(OverlapPolicy(running="cancel", deliver="all"))), FakeChannel())
    serve_tool(monkeypatch, agent)
    gate = _gate_cancel_marker_reads(monkeypatch)

    id1 = await _accept("one", "P1")
    await asyncio.wait_for(agent.entered.wait(), WAIT_TIMEOUT_S)
    id2 = await _accept("two", "P2")
    id3 = await _accept("three", "P3")
    gate.set()  # the whole burst is accepted before the watcher observes the marker

    await poll_until(lambda: record_is(id1, DeliveryStatus.SUPERSEDED))
    agent.release.set()
    await _settle()

    r1, r2, r3 = await _record(id1), await _record(id2), await _record(id3)
    assert r1.delivery_status is DeliveryStatus.SUPERSEDED
    assert r1.successor_id in (id2, id3)
    assert r2.answer_status == "answered"
    # The lead's whole text is the superseded text then the batch texts, in acceptance order.
    assert r2.answer == "echo: one\n\ntwo\n\nthree"
    assert r3.delivery_status is DeliveryStatus.MERGED
    assert r3.successor_id == id2


# -- the settle window -------------------------------------------------------


@pytest.mark.usefixtures("jq_on_the_loop")
@in_virtual_time
async def test_settle_window_rides_a_burst_into_one_turn(conversations_env, monkeypatch):
    # deliver=all + settle: a turn starts after the window, gathering every message the burst
    # dropped in it, so one turn carries all three.
    tools = _wire_tool(monkeypatch, lambda kw: kw.get("message"))
    route = _tool_route(OverlapPolicy(deliver="all", settle_seconds=1), start_expr=".")
    _wire(monkeypatch, FakeManager(route), FakeChannel())

    # Each message of the burst lands inside the lead's settle window, at its own moment.
    id1 = await _accept("one", "P1")
    await asyncio.sleep(0.2)
    id2 = await _accept("two", "P2")
    await asyncio.sleep(0.2)
    id3 = await _accept("three", "P3")
    await _settle()

    r1 = await _record(id1)
    assert r1.answer_status == "answered"
    # The one dispatched turn carried the whole burst as its ``messages`` and whole ``message``.
    captured = tools.calls[0]["arguments"]
    assert [m["text"] for m in captured["messages"]] == ["one", "two", "three"]
    assert captured["message"] == "one\n\ntwo\n\nthree"
    assert (await _record(id2)).delivery_status is DeliveryStatus.MERGED
    assert (await _record(id3)).delivery_status is DeliveryStatus.MERGED


_PHOTO = MediaItem(kind=MediaKind.IMAGE, url="https://cdn.example/photo.jpg")
_SERVED_PHOTO_ID = "p" * 43
_SERVED_PHOTO = MediaItem(kind=MediaKind.IMAGE, url=f"{MEDIA_ROUTE_PREFIX}{_SERVED_PHOTO_ID}")


async def _accept_photo(pid: str, *, photo: MediaItem = _PHOTO) -> str:
    return await intake_module.accept(
        "twilio",
        _OUR,
        _ADDR,
        _ADDR,
        "[photo]",
        pid,
        medium_message_id=None,
        reply_to_medium_message_id=None,
        attachments=[photo],
    )


@pytest.mark.usefixtures("jq_on_the_loop")
@in_virtual_time
async def test_a_text_then_a_photo_inside_the_window_are_one_turn_whose_program_reads_both_in_order(
    conversations_env, monkeypatch
):
    tools = _wire_tool(monkeypatch, lambda kw: "ok")
    route = _tool_route(OverlapPolicy(deliver="all", settle_seconds=1), start_expr=".")
    _wire(monkeypatch, FakeManager(route), FakeChannel())

    await _accept("one", "P1")
    await asyncio.sleep(0.2)
    await _accept_photo("P2")
    await _settle()

    (call,) = tools.calls
    captured = call["arguments"]
    assert captured["message"] == "one\n\n[photo]"
    assert captured["attachments"] == [_PHOTO.model_dump(mode="json")]
    assert [(m["text"], m.get("attachments")) for m in captured["messages"]] == [
        ("one", None),
        ("[photo]", [_PHOTO.model_dump(mode="json")]),
    ]


@pytest.mark.usefixtures("jq_on_the_loop")
@in_virtual_time
async def test_a_text_then_a_photo_inside_the_window_are_one_session_input_with_both_in_order(
    conversations_env, monkeypatch
):
    from tai42_skeleton.conversations.turn import session_turn as session_turn_module
    from tai42_skeleton.interactions import hand_over as hand_over_module

    bodies: list[SessionInput] = []

    async def _deliver(session_id, body, *, reply_to, input_id, **shaping):
        bodies.append(body)
        return {"input_id": input_id, "turn": None}

    async def _unheld(input_id):
        return None

    async def _turn_ended(session_id, input_id):
        return None

    route = _echo_route(OverlapPolicy(deliver="all", settle_seconds=1)).model_copy(
        update={"target_kind": "session", "target_name": "s-1"}
    )
    _wire(monkeypatch, FakeManager(route), FakeChannel())
    every_target_stands(monkeypatch)
    monkeypatch.setattr(hand_over_module, "deliver_input", _deliver)
    monkeypatch.setattr(hand_over_module, "find_input", _unheld)
    monkeypatch.setattr(session_turn_module, "until_input_ended", _turn_ended)

    await _accept("one", "P1")
    await asyncio.sleep(0.2)
    await _accept_photo("P2", photo=_SERVED_PHOTO)
    await _settle()

    assert bodies == [SessionInput(text="one\n\n[photo]", attachments=[_SERVED_PHOTO_ID])]


def test_the_turn_s_files_are_the_gathered_messages_in_order_under_deliver_all_and_the_lead_s_under_one():
    lead = _msg_record("m2", 2.0, "two").model_copy(update={"inbound_attachments": [_PHOTO]})
    follower = _msg_record("m3", 3.0, "three")
    dropped = _msg_record("m1", 1.0, "one").model_copy(update={"inbound_attachments": [_PHOTO, _PHOTO]})
    batch = overlap_module.Batch(lead=lead, members=[lead, follower], superseded=[dropped])
    lead_files = [_PHOTO]

    gathered = overlap_module.turn_attachments(_tool_route(OverlapPolicy(deliver="all")), batch, lead_files)
    alone = overlap_module.turn_attachments(_tool_route(OverlapPolicy()), batch, lead_files)
    none = overlap_module.turn_attachments(
        _tool_route(OverlapPolicy(deliver="all")), overlap_module.Batch(lead=follower, members=[follower]), None
    )

    assert gathered == [_PHOTO, _PHOTO, _PHOTO]
    assert alone is lead_files
    assert none is None


@pytest.mark.usefixtures("jq_on_the_loop")
@in_virtual_time
async def test_settle_window_is_fixed_from_the_lead_and_keeps_the_intake_lease_live(conversations_env, monkeypatch):
    # A long settle window: the lead's intake lease keeps refreshing across it, so a re-drive
    # never reaps the settling turn.
    monkeypatch.setenv("CONVERSATIONS_INTAKE_CLAIM_LEASE_SECONDS", "2")
    monkeypatch.setenv("CONVERSATIONS_INTAKE_CLAIM_REFRESH_SECONDS", "1")
    caps_module._CAPS_CACHE.clear()
    _wire_tool(monkeypatch, lambda kw: "ok")
    route = _tool_route(OverlapPolicy(deliver="all", settle_seconds=3), start_expr=".")
    _wire(monkeypatch, FakeManager(route), FakeChannel())

    id1 = await _accept("one", "P1")
    at_accept = await _intake_lease_expiry(conversations_env, id1)
    # Past the original lease, while the turn is still inside its settle window: the beats at 1 s
    # and 2 s each re-took the lease for 2 s more.
    await asyncio.sleep(2.3)
    assert await _intake_lease_expiry(conversations_env, id1) == pytest.approx(at_accept + 2, abs=0.001)
    at_settle = (await _record(id1)).delivery_status
    assert at_settle is DeliveryStatus.ACCEPTED  # still settling, not reaped

    await redrive_module.redrive_accepted()
    await asyncio.sleep(0)
    assert (await _record(id1)).delivery_status is DeliveryStatus.ACCEPTED
    await _settle()
    assert (await _record(id1)).answer_status == "answered"


# -- the marker: set only for cancel message routes --------------------------


async def test_the_cancel_marker_is_set_only_for_a_cancel_message_route(conversations_env, monkeypatch):
    agent = EchoTool()
    serve_tool(monkeypatch, agent)
    settings = ConversationsSettings()

    # A continue route sets no marker.
    _wire(monkeypatch, FakeManager(_echo_route(OverlapPolicy())), FakeChannel())
    await _accept("hi", "P1")
    await _settle()
    assert conversations_env._strings.get(settings.keyspace.overlap_cancel_key(f"bridge:line:{_ADDR}")) is None

    # A cancel route sets it to the accepted message.
    caps_module._CAPS_CACHE.clear()
    _wire(monkeypatch, FakeManager(_echo_route(OverlapPolicy(running="cancel"))), FakeChannel())
    mid = await _accept("hey", "P2")
    marker = conversations_env._strings.get(settings.keyspace.overlap_cancel_key(f"bridge:line:{_ADDR}"))
    assert marker is not None
    import json

    assert json.loads(marker)["message_id"] == mid


@in_virtual_time
async def test_the_watcher_ignores_a_marker_not_newer_than_the_batch(conversations_env, monkeypatch):
    # A cancel route with a single message: the marker names that same message, never newer
    # than the batch, so the turn runs to a normal answer.
    monkeypatch.setenv("CONVERSATIONS_OVERLAP_CANCEL_POLL_SECONDS", "0.02")
    caps_module._CAPS_CACHE.clear()
    agent = BlockingTool()
    _wire(monkeypatch, FakeManager(_echo_route(OverlapPolicy(running="cancel"))), FakeChannel())
    serve_tool(monkeypatch, agent)

    mid = await _accept("solo", "P1")
    await asyncio.wait_for(agent.entered.wait(), WAIT_TIMEOUT_S)
    await asyncio.sleep(0.1)  # the watcher has polled the marker at least once
    assert (await _record(mid)).delivery_status is DeliveryStatus.ACCEPTED  # not cancelled
    agent.release.set()
    await _settle()
    assert (await _record(mid)).answer == "echo: solo"


# -- superseded is never delivered; a follower gone is skipped ----------------


async def test_a_superseded_channel_record_is_terminal_and_never_sent(conversations_env, monkeypatch):
    monkeypatch.setenv("CONVERSATIONS_OVERLAP_CANCEL_POLL_SECONDS", "0.02")
    caps_module._CAPS_CACHE.clear()
    agent = BlockingTool()
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_echo_route(OverlapPolicy(running="cancel"))), channel)
    serve_tool(monkeypatch, agent)

    id1 = await _accept("one", "P1")
    await asyncio.wait_for(agent.entered.wait(), WAIT_TIMEOUT_S)
    id2 = await _accept("two", "P2")
    await poll_until(lambda: record_is(id1, DeliveryStatus.SUPERSEDED))
    agent.release.set()
    await _settle()

    r1 = await _record(id1)
    assert r1.delivery_status is DeliveryStatus.SUPERSEDED
    assert r1.answer_status is None
    assert r1.successor_id == id2
    # Only message 2's answer was ever sent; the superseded message 1 sent nothing.
    assert [n.message for n in channel.sends] == ["echo: two"]


@pytest.mark.usefixtures("jq_on_the_loop")
@in_virtual_time
async def test_a_follower_already_gone_is_skipped_by_the_merge(conversations_env, monkeypatch):
    # A follower whose record left ``accepted`` before the lead's gather is not merged and not
    # carried: the merge transition refuses it and it keeps its own outcome.
    tools = _wire_tool(monkeypatch, lambda kw: "ok")
    route = _tool_route(OverlapPolicy(deliver="all", settle_seconds=1), start_expr=".")
    _wire(monkeypatch, FakeManager(route), FakeChannel())

    await _accept("one", "P1")
    await asyncio.sleep(0.2)
    id2 = await _accept("two", "P2")
    # Move message 2 off ``accepted`` before the lead gathers it (a racing terminal).
    await poll_until(lambda: record_is(id2, DeliveryStatus.ACCEPTED))
    two = await _record(id2)
    await _store().complete_silent(
        ConversationRecord.model_validate(
            two.model_dump() | {"answer_status": None, "answer": None, "delivery_status": "silent"}
        )
    )
    await _settle()

    captured = tools.calls[0]["arguments"]
    assert [m["text"] for m in captured["messages"]] == ["one"]  # 2 was skipped, not merged
    assert (await _record(id2)).delivery_status is DeliveryStatus.SILENT  # its own outcome stands


# -- the event door is excluded by kind --------------------------------------


async def test_an_event_turn_is_never_merged_superseded_or_a_canceller(conversations_env, monkeypatch):
    # An event record on a cancel+all route runs as its own turn: excluded by kind, so no
    # batching, and it sets no cancel marker.
    from tai42_contract.conversations import ConversationEvent, ConversationEventSubmission

    route = _tool_route(OverlapPolicy(running="cancel", deliver="all"), start_expr=".")
    _wire(monkeypatch, FakeManager(route), FakeChannel())
    settings = ConversationsSettings()
    thread_id = f"bridge:tool-line:{_ADDR}"

    # Seed the thread with a message turn (which sets the cancel marker), then clear the marker
    # so the event's non-effect is isolated.
    conversations_env.seed_route("tool-line")
    _wire_tool(monkeypatch, lambda kw: "seed")
    await _accept("hello", "SEED")
    await _settle()
    conversations_env._strings.pop(settings.keyspace.overlap_cancel_key(thread_id), None)

    tools = _wire_tool(monkeypatch, lambda kw: "ok")
    submission = ConversationEventSubmission(
        thread_id=thread_id, event=ConversationEvent(event_id="E1", kind="ping", payload={"x": 1})
    )
    result = await event_door_module.submit_event("tool-line", submission, "svc-int", client_connected=_connected)
    await _settle()

    record = await _record(result.message_id)
    assert record.inbound_kind == "event"
    assert record.delivery_status not in (DeliveryStatus.MERGED, DeliveryStatus.SUPERSEDED)
    # An event turn carries no ``messages`` key and set no cancel marker.
    assert "messages" not in tools.calls[-1]["arguments"]
    assert conversations_env._strings.get(settings.keyspace.overlap_cancel_key(thread_id)) is None


class _BlockingTools(DeclaresNoRunKind):
    """A tool registry whose ``run_tool`` blocks until released — so a participant message can be
    accepted on the thread while a tool (here an event) turn is genuinely in flight."""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def run_tool(self, key: str, arguments: dict, *, offload_sync: bool = False, extras=None, retry=None) -> str:
        self.calls.append({"key": key, "arguments": arguments})
        self.entered.set()
        await park_until(self.release)
        return "ok"


@pytest.mark.usefixtures("jq_on_the_loop")
@in_virtual_time
async def test_an_event_turn_on_a_cancel_route_arms_no_watcher_and_survives_a_newer_message(
    conversations_env, monkeypatch
):
    # An event turn on a running="cancel" route must NOT arm the cancel watcher: an event turn is
    # never a canceller and is never superseded. A participant message accepted on the same thread
    # WHILE the event turn is in flight writes a strictly-newer cancel marker; an armed event
    # watcher would read it and supersede the event turn, delivering nothing. Under the shared
    # is_message_turn gate the event turn arms no watcher, completes answered, and the message
    # then runs its own turn.
    from tai42_contract.conversations import ConversationEvent, ConversationEventSubmission

    monkeypatch.setenv("CONVERSATIONS_OVERLAP_CANCEL_POLL_SECONDS", "0.02")
    caps_module._CAPS_CACHE.clear()
    route = _tool_route(OverlapPolicy(running="cancel", deliver="all"), start_expr=".")
    _wire(monkeypatch, FakeManager(route), FakeChannel())
    settings = ConversationsSettings()
    thread_id = f"bridge:tool-line:{_ADDR}"

    # Record the batch lead of every cancel_watch entry: the event turn arming no watcher is
    # proven by its id never appearing, while the later message turn legitimately arms its own.
    watched_leads: list[str] = []
    real_cancel_watch = overlap_module.cancel_watch

    @asynccontextmanager
    async def _recording_cancel_watch(route, batch):
        watched_leads.append(batch.lead.message_id)
        async with real_cancel_watch(route, batch):
            yield

    monkeypatch.setattr(overlap_module, "cancel_watch", _recording_cancel_watch)

    # Seed the thread with a quick message turn so the event has a thread to enter, then clear the
    # marker that seed wrote so only the later message's marker is in play.
    conversations_env.seed_route("tool-line")
    _wire_tool(monkeypatch, lambda kw: "seed")
    await _accept("hello", "SEED")
    await _settle()
    conversations_env._strings.pop(settings.keyspace.overlap_cancel_key(thread_id), None)
    watched_leads.clear()

    tools = _BlockingTools()
    serve_tool(monkeypatch, tools)

    submission = ConversationEventSubmission(
        thread_id=thread_id, event=ConversationEvent(event_id="E1", kind="ping", payload={"x": 1})
    )
    event_result = await event_door_module.submit_event("tool-line", submission, "svc-int", client_connected=_connected)
    await asyncio.wait_for(tools.entered.wait(), WAIT_TIMEOUT_S)  # the event turn is dispatched and in flight

    # A newer participant message: its accept writes a strictly-newer cancel marker while the event
    # turn is still running. An armed event watcher would read this marker and supersede the event.
    await asyncio.sleep(0.01)
    newer_id = await _accept("newer", "PNEW")
    marker = await overlap_module._read_cancel_marker(settings, settings.keyspace.overlap_cancel_key(thread_id))
    assert marker is not None
    assert marker.message_id == newer_id
    await asyncio.sleep(0.1)  # several poll intervals: an armed watcher would have fired by now

    tools.release.set()
    await _settle()

    event_record = await _record(event_result.message_id)
    assert event_record.inbound_kind == "event"
    assert event_record.answer_status == "answered"
    assert event_record.delivery_status not in (DeliveryStatus.MERGED, DeliveryStatus.SUPERSEDED)
    # No watcher was ever armed for the event turn; the later message turn armed its own.
    assert event_result.message_id not in watched_leads
    assert newer_id in watched_leads
    # The message then ran its own turn.
    newer_record = await _record(newer_id)
    assert newer_record.answer_status == "answered"


# -- the API door delivers merged/superseded markers --------------------------


async def test_the_api_door_sync_wait_returns_a_superseded_marker_with_successor(conversations_env, monkeypatch):
    monkeypatch.setenv("CONVERSATIONS_OVERLAP_CANCEL_POLL_SECONDS", "0.02")
    caps_module._CAPS_CACHE.clear()
    agent = BlockingTool()
    _wire(
        monkeypatch,
        FakeManager(_echo_route(OverlapPolicy(running="cancel"), door="api:conversations-messages", route_name="chat")),
    )
    serve_tool(monkeypatch, agent)

    first = asyncio.create_task(
        api_door_module.submit_api_message(
            "chat", "user-7", "one", "alice", WAIT_TIMEOUT_S, client_connected=_connected
        )
    )
    await asyncio.wait_for(agent.entered.wait(), WAIT_TIMEOUT_S)
    second = asyncio.create_task(
        api_door_module.submit_api_message("chat", "user-7", "two", "alice", 5, client_connected=_connected)
    )
    result1 = await asyncio.wait_for(first, WAIT_TIMEOUT_S)  # superseded once the watcher fires
    agent.release.set()  # let the second (surviving) turn finish
    result2 = await asyncio.wait_for(second, WAIT_TIMEOUT_S)
    await _settle()

    # The first turn was superseded by the second; its sync-wait carries the marker.
    assert result1.answer is not None
    assert result1.answer.status == "superseded"
    assert result1.answer.successor_id == result2.message_id
    r1 = await _record(result1.message_id)
    assert r1.delivery_status is DeliveryStatus.DELIVERED  # the marker was delivered
    assert r1.answer_status == "superseded"


async def test_the_api_door_posts_a_merged_marker_to_the_callback(conversations_env, monkeypatch):
    posted: list = []

    async def _post(url, body, signature, timeout_seconds):
        import json

        posted.append(json.loads(body))
        return 200

    monkeypatch.setattr(delivery_api_module, "_post_callback", _post)
    route = _echo_route(
        OverlapPolicy(deliver="all", settle_seconds=1), door="api:conversations-messages", route_name="chat"
    )
    _wire(monkeypatch, FakeManager(route))
    _wire_tool(monkeypatch, echo)

    lead = asyncio.create_task(
        api_door_module.submit_api_message("chat", "user-7", "one", "alice", 0, client_connected=_connected)
    )
    r_lead = await asyncio.wait_for(lead, WAIT_TIMEOUT_S)  # accepted, its turn inside the settle window
    follower = asyncio.create_task(
        api_door_module.submit_api_message("chat", "user-7", "two", "alice", 0, client_connected=_connected)
    )
    r_follower = await asyncio.wait_for(follower, WAIT_TIMEOUT_S)
    await _settle()

    merged = await _record(r_follower.message_id)
    assert merged.answer_status == "merged"
    assert merged.successor_id == r_lead.message_id
    assert merged.delivery_status is DeliveryStatus.DELIVERED
    # The callback body for the follower carries the merged marker and its successor.
    bodies = {b["message_id"]: b for b in posted}
    assert bodies[r_follower.message_id]["status"] == "merged"
    assert bodies[r_follower.message_id]["successor_id"] == r_lead.message_id
    assert "answer" not in bodies[r_follower.message_id]


# -- a manual batch reaches the next turn's memory ----------------------------


# -- the ambient turn ref + the yielded tool ----------------------------------


async def test_the_ambient_turn_ref_is_set_around_the_tool_branch(conversations_env, monkeypatch):
    seen: list[ConversationTurnRef | None] = []

    def _capture(kw):
        seen.append(current_conversation_turn())
        return "ok"

    _wire_tool(monkeypatch, _capture)
    _wire(monkeypatch, FakeManager(_tool_route(OverlapPolicy())), FakeChannel())

    mid = await _accept("hi", "P1")
    await _settle()
    # Deposited around the run with the turn's lead id, and reset once the turn is over.
    assert seen[0] == ConversationTurnRef(message_id=mid, route_name="tool-line")
    assert current_conversation_turn() is None


async def test_the_ambient_turn_ref_is_set_around_the_session_branch(conversations_env, monkeypatch):
    from tai42_skeleton.conversations.turn import session_turn as session_turn_module

    seen: list[ConversationTurnRef | None] = []

    async def _deliver(route, text, *, record, attachments):
        seen.append(current_conversation_turn())
        return _SilentOutcome()

    route = _echo_route(OverlapPolicy()).model_copy(update={"target_kind": "agent"})
    _wire(monkeypatch, FakeManager(route), FakeChannel())
    monkeypatch.setattr(session_turn_module, "_run_session_turn", _deliver)

    mid = await _accept("hi", "P1")
    await _settle()
    assert seen[0] == ConversationTurnRef(message_id=mid, route_name="line")
    assert current_conversation_turn() is None


async def test_a_tool_that_yields_resolves_the_turn_superseded(conversations_env, monkeypatch):
    def _yield(kw):
        raise TurnSupersededError("newer-1")

    _wire_tool(monkeypatch, _yield)
    _wire(monkeypatch, FakeManager(_tool_route(OverlapPolicy())), FakeChannel())

    mid = await _accept("hi", "P1")
    await _settle()
    record = await _record(mid)
    assert record.delivery_status is DeliveryStatus.SUPERSEDED
    assert record.successor_id == "newer-1"
    assert record.answer_status is None


# -- the payload shapes: whole text, batch, superseded ------------------------


def _msg_record(message_id: str, created_at: float, text: str, door: str = "channel:twilio") -> ConversationRecord:
    channel_route = _tool_route(OverlapPolicy(deliver="all"))
    route = (
        channel_route
        if door.startswith("channel:")
        else _echo_route(OverlapPolicy(), door="api:conversations-messages")
    )
    record = record_module._new_record(
        route=route,
        message_id=message_id,
        thread_id="bridge:tool-line:x",
        client_address="x" if door == "api:conversations-messages" else _ADDR,
        caller_principal="alice" if door == "api:conversations-messages" else None,
        provider_message_id=None if door == "api:conversations-messages" else f"PID-{message_id}",
        inbound_text=text,
        delivery_status=DeliveryStatus.ACCEPTED,
    )
    return record.model_copy(update={"created_at": created_at, "updated_at": created_at})


def test_the_tool_payload_carries_messages_and_superseded_under_deliver_all():
    route = _tool_route(OverlapPolicy(deliver="all"), start_expr=".")
    lead = _msg_record("m2", 2.0, "two")
    follower = _msg_record("m3", 3.0, "three").model_copy(
        update={"inbound_form": {"size": "M"}, "inbound_form_tag": "ref-3"}
    )
    dropped = _msg_record("m1", 1.0, "one")
    batch = overlap_module.Batch(lead=lead, members=[lead, follower], superseded=[dropped])

    payload = turn_payload(
        route,
        "one\n\ntwo\n\nthree",
        _ADDR,
        "bridge:tool-line:x",
        record=lead,
        batch=batch,
        person=None,
        locales=(),
        params=None,
        form=None,
        form_tag=None,
        attachments=None,
        location=None,
        reply_window=NO_REPLY_WINDOW,
        unseen=NO_UNSEEN,
    )
    assert payload["message"] == "one\n\ntwo\n\nthree"
    # A batch member's own form_tag rides its entry beside its form, only when it carried one.
    assert payload["messages"] == [
        {"id": "m2", "text": "two", "accepted_at": 2.0},
        {"id": "m3", "text": "three", "accepted_at": 3.0, "form": {"size": "M"}, "form_tag": "ref-3"},
    ]
    assert payload["superseded"] == [{"id": "m1", "text": "one", "accepted_at": 1.0}]


def test_the_tool_payload_is_byte_identical_under_deliver_one():
    route = _tool_route(OverlapPolicy(), start_expr=".")
    lead = _msg_record("m1", 1.0, "one")
    batch = overlap_module.Batch(lead=lead, members=[lead])

    payload = turn_payload(
        route,
        "one",
        _ADDR,
        "bridge:tool-line:x",
        record=lead,
        batch=batch,
        person=None,
        locales=(),
        params=None,
        form=None,
        form_tag=None,
        attachments=None,
        location=None,
        reply_window=NO_REPLY_WINDOW,
        unseen=NO_UNSEEN,
    )
    assert "messages" not in payload
    assert "superseded" not in payload
    assert payload["message"] == "one"


# -- what a turn carries of the messages overtaken before it ------------------


_CARRY_THREAD = "bridge:line:carry"
_CARRY_BASE = 1_700_000_000.0


def _overtaken(message_id: str, at: float, outcome: DeliveryStatus, successor_id: str) -> ConversationRecord:
    return _waiting(message_id, at).model_copy(update={"delivery_status": outcome, "successor_id": successor_id})


def _waiting(message_id: str, at: float, text: str | None = None, **over: object) -> ConversationRecord:
    record = record_module._new_record(
        route=_echo_route(OverlapPolicy(deliver="all")),
        message_id=message_id,
        thread_id=_CARRY_THREAD,
        client_address=_ADDR,
        caller_principal=None,
        provider_message_id=f"P-{message_id}",
        inbound_text=text or f"text {message_id}",
        delivery_status=DeliveryStatus.ACCEPTED,
        **over,  # type: ignore[arg-type]
    )
    created_at = _CARRY_BASE + at
    return record.model_copy(update={"created_at": created_at, "updated_at": created_at})


async def _seed_carried(*records: ConversationRecord) -> None:
    for record in records:
        lease = "w" if record.delivery_status is DeliveryStatus.ACCEPTED else None
        await create_record(_store(), record, intake_token=lease)


def _ids(records: list[ConversationRecord]) -> list[str]:
    return [record.message_id for record in records]


async def test_a_turn_carries_every_message_overtaken_on_the_way_to_it(conversations_env, monkeypatch):
    route = _echo_route(OverlapPolicy(deliver="all"))
    _wire(monkeypatch, FakeManager(route), FakeChannel())
    lead = _waiting("lead", 5)
    await _seed_carried(
        _overtaken("a", 1, DeliveryStatus.SUPERSEDED, "b"),
        _overtaken("b", 2, DeliveryStatus.SUPERSEDED, "lead"),
        _overtaken("m", 3, DeliveryStatus.MERGED, "b"),
        lead,
        _waiting("f", 6),
    )

    batch = await overlap_module.resolve_batch(route, lead)

    assert batch is not None
    assert (_ids(batch.superseded), _ids(batch.members)) == (["a", "b", "m"], ["lead", "f"])
    assert overlap_module.turn_text(route, batch, "text lead") == "\n\n".join(
        f"text {message_id}" for message_id in ("a", "b", "m", "lead", "f")
    )
    delivered = await overlap_module.delivered_batch(route, lead)
    assert (_ids(delivered.superseded), _ids(delivered.members)) == (["a", "b", "m"], ["lead", "f"])


async def test_what_a_completed_or_a_handed_turn_carried_is_carried_by_no_later_one(conversations_env, monkeypatch):
    route = _echo_route(OverlapPolicy(deliver="all"))
    _wire(monkeypatch, FakeManager(route), FakeChannel())
    lead = _waiting("lead", 7)
    await _seed_carried(
        _overtaken("a", 1, DeliveryStatus.SUPERSEDED, "done"),
        _waiting("done", 2).model_copy(update={"delivery_status": DeliveryStatus.SILENT}),
        _overtaken("b", 3, DeliveryStatus.SUPERSEDED, "handed"),
        _overtaken("handed", 4, DeliveryStatus.SUPERSEDED, "lead"),
        _overtaken("m", 5, DeliveryStatus.MERGED, "handed"),
        lead,
    )
    await _store().mark_turn_handed(
        "handed", TurnHanding(target=("session", "s-1"), unseen_pending=[], memory_appended=None)
    )

    batch = await overlap_module.resolve_batch(route, lead)

    assert batch is not None
    assert batch.superseded == []


def test_each_carried_message_s_entry_has_its_own_params():
    route = _tool_route(OverlapPolicy(deliver="all"), start_expr=".")
    dropped = _waiting("m1", 1, inbound_params={"ref": "r-1"})
    lead = _waiting("m2", 2, inbound_params={"ref": "r-2"})
    batch = overlap_module.Batch(lead=lead, members=[lead], superseded=[dropped])

    payload = turn_payload(
        route,
        "text m1\n\ntext m2",
        _ADDR,
        _CARRY_THREAD,
        record=lead,
        batch=batch,
        person=None,
        locales=(),
        params={"ref": "r-2"},
        form=None,
        form_tag=None,
        attachments=None,
        location=None,
        reply_window=NO_REPLY_WINDOW,
        unseen=NO_UNSEEN,
    )

    assert [entry["params"] for entry in cast("list[dict[str, Any]]", payload["messages"])] == [{"ref": "r-2"}]
    assert [entry["params"] for entry in cast("list[dict[str, Any]]", payload["superseded"])] == [{"ref": "r-1"}]


# -- a pairing message is a turn of its own -----------------------------------


@pytest.mark.parametrize("text", ["/link", "/unlink", "join with LINK-ABCD1234"])
async def test_a_pairing_message_is_gathered_into_no_turn_and_ends_the_gather_before_it(
    conversations_env, monkeypatch, text
):
    route = _echo_route(OverlapPolicy(deliver="all"))
    _wire(monkeypatch, FakeManager(route), FakeChannel())
    lead, pairing = _waiting("lead", 1), _waiting("p", 3, text, multichannel=True)
    after = _waiting("after", 4)
    await _seed_carried(lead, _waiting("f", 2), pairing, after)

    first = await overlap_module.resolve_batch(route, lead)
    own = await overlap_module.resolve_batch(route, pairing)
    last = await overlap_module.resolve_batch(route, after)

    assert first is not None
    assert own is not None
    assert last is not None
    assert [_ids(batch.members) for batch in (first, own, last)] == [["lead", "f"], ["p"], ["after"]]
    # The turn reads the door's own text, never the stored, masked one.
    assert overlap_module.turn_text(route, own, text) == text


@pytest.mark.parametrize("deliver", ["one", "all"])
async def test_a_pairing_message_overtakes_no_turn_and_none_overtakes_it(conversations_env, monkeypatch, deliver):
    # Three messages on a cancelling route: one running, a pairing message and one more behind it.
    monkeypatch.setenv("CONVERSATIONS_OVERLAP_CANCEL_POLL_SECONDS", "0.02")
    caps_module._CAPS_CACHE.clear()
    route = _echo_route(OverlapPolicy(running="cancel", deliver=deliver))
    _wire(monkeypatch, FakeManager(route), FakeChannel())
    agent = BlockingTool()
    serve_tool(monkeypatch, agent)
    watched: list[str] = []
    real_watch = overlap_module.cancel_watch

    @asynccontextmanager
    async def _recording_watch(route, batch):
        watched.append(batch.lead.message_id)
        async with real_watch(route, batch):
            yield

    monkeypatch.setattr(overlap_module, "cancel_watch", _recording_watch)
    settings = ConversationsSettings()
    marker_key = settings.keyspace.overlap_cancel_key(_CARRY_THREAD)

    async def _schedule(record: ConversationRecord, text: str) -> asyncio.Future[ConversationRecord]:
        caps = caps_module.get_turn_caps()
        caps.reserve_thread_slot(record.thread_id)
        await create_record(_store(), record, intake_token="w")
        return await schedule_module._schedule_turn(
            caps, route=route, intake=record, text=text, intake_token="w", deliver_on_completion=False
        )

    running = await _schedule(_waiting("one", 1), "text one")
    await asyncio.wait_for(agent.entered.wait(), WAIT_TIMEOUT_S)
    pairing = await _schedule(_waiting("p", 2, "/link", multichannel=True), "/link")
    marker = await overlap_module._read_cancel_marker(settings, marker_key)
    assert marker is not None
    assert marker.message_id == "one"
    last = await _schedule(_waiting("two", 3), "text two")
    agent.release.set()
    records = [await asyncio.wait_for(turn, WAIT_TIMEOUT_S) for turn in (running, pairing, last)]
    await _settle()

    assert records[1].delivery_status is DeliveryStatus.PENDING_DELIVERY
    assert records[1].answer == "echo: /link"
    assert records[2].answer_status == "answered"
    assert watched == ["one", "two"]


@pytest.mark.parametrize("running", ["continue", "cancel"])
async def test_a_code_sent_behind_a_running_turn_of_a_gathering_route_is_redeemed(
    conversations_env, monkeypatch, running
):
    seed_target_config(conversations_env)
    minting = pairing_channel_route(route_name="line-b", our_identity="+15550009999")
    code = await mint_via_link(monkeypatch, conversations_env, minting, address="+15550003333")
    route = pairing_channel_route(route_name="line").model_copy(
        update={"overlap": OverlapPolicy(running=running, deliver="all")}
    )
    agent = BlockingTool()
    _wire(monkeypatch, FakeManager(route, minting), FakeChannel())
    serve_tool(monkeypatch, agent)

    await _accept("one", "P1")
    await asyncio.wait_for(agent.entered.wait(), WAIT_TIMEOUT_S)
    redeem_id = await _accept(f"join {code}", "P2")
    agent.release.set()
    await _settle()

    redeemed = await _record(redeem_id)
    assert (redeemed.pairing, redeemed.inbound_text) == (True, "join LINK-********")
    assert agent.calls == ["one"]  # the code reached no target
    persons = [
        await person_store().get_person(ASSISTANT_TARGET, door="channel:twilio", our_identity=identity, address=address)
        for identity, address in ((_OUR, _ADDR), ("+15550009999", "+15550003333"))
    ]
    assert persons[0] is not None
    assert persons[0] == persons[1]


# -- cross-worker: the watcher reads the shared marker ------------------------


async def test_a_marker_a_sibling_worker_set_cancels_the_running_turn(conversations_env, monkeypatch):
    # The watcher reads the marker from the shared record redis, so a marker another worker wrote
    # (here, written directly) cancels this worker's running turn — the cross-worker path.
    monkeypatch.setenv("CONVERSATIONS_OVERLAP_CANCEL_POLL_SECONDS", "0.02")
    caps_module._CAPS_CACHE.clear()
    agent = BlockingTool()
    _wire(monkeypatch, FakeManager(_echo_route(OverlapPolicy(running="cancel"))), FakeChannel())
    serve_tool(monkeypatch, agent)

    id1 = await _accept("one", "P1")
    await asyncio.wait_for(agent.entered.wait(), WAIT_TIMEOUT_S)
    # A sibling worker accepts a newer message on the same thread and writes its marker.
    import json

    settings = ConversationsSettings()
    key = settings.keyspace.overlap_cancel_key(f"bridge:line:{_ADDR}")
    conversations_env._strings[key] = json.dumps({"message_id": "sibling-newer", "created_at": time.time() + 10})

    await poll_until(lambda: record_is(id1, DeliveryStatus.SUPERSEDED))
    r1 = await _record(id1)
    assert r1.delivery_status is DeliveryStatus.SUPERSEDED
    assert r1.successor_id == "sibling-newer"


# -- _spawn_delivery_on_success skips channel overlap terminals ---------------


@pytest.mark.parametrize("status", [DeliveryStatus.MERGED, DeliveryStatus.SUPERSEDED])
async def test_a_channel_overlap_terminal_spawns_no_delivery(conversations_env, monkeypatch, status):
    spawned: list[str] = []
    monkeypatch.setattr("tai42_skeleton.conversations.turn.schedule.spawn_delivery", lambda mid: spawned.append(mid))
    record = _msg_record("m9", 1.0, "one")
    terminal = ConversationRecord.model_validate(
        record.model_dump() | {"delivery_status": status.value, "answer_status": None, "successor_id": "lead"}
    )

    async def _done() -> ConversationRecord:
        return terminal

    task = asyncio.create_task(_done())
    await task
    schedule_module._spawn_delivery_on_success(task, "m9")
    assert spawned == []  # a channel merged/superseded record is terminal; nothing is delivered


# -- the record store refuses without a backend; the outcome writes outside the cancel watch ---


async def test_a_missing_conversations_backend_refuses_the_cancel_marker_loudly(monkeypatch):
    # The record store refuses to construct without the conversations Redis, so the overlap
    # machinery has no silent in-memory no-op branch: a missing backend is the store's loud 501,
    # never a quiet continue.
    from tai42_skeleton.operations.errors import NotSupportedError

    monkeypatch.delenv("CONVERSATIONS_REDIS_URL", raising=False)
    settings = ConversationsSettings()
    assert settings.in_memory
    with pytest.raises(NotSupportedError):
        _store()

    record = _msg_record("m1", 1.0, "one")
    with pytest.raises(NotSupportedError):
        await overlap_module.set_cancel_marker(record)


async def test_a_cancel_route_persists_the_outcome_outside_the_cancel_watch(conversations_env, monkeypatch):
    # The outcome write happens AFTER the cancel watch has torn down, so a watcher cancel can never
    # land between the write and the teardown and orphan an answered record to the stalled-delivery
    # sweep. The ordering is the guarantee.
    from tai42_skeleton.conversations.turn import target as target_module

    order: list[str] = []
    real_watch = overlap_module.cancel_watch
    real_persist = target_module._persist_completed

    @asynccontextmanager
    async def _recording_watch(route, batch):
        async with real_watch(route, batch):
            yield
        order.append("watch-exit")

    async def _recording_persist(completed, message_id, *, route, owed_greeting_thread_id=None):
        order.append("persist")
        return await real_persist(completed, message_id, route=route, owed_greeting_thread_id=owed_greeting_thread_id)

    monkeypatch.setattr(overlap_module, "cancel_watch", _recording_watch)
    monkeypatch.setattr(target_module, "_persist_completed", _recording_persist)

    agent = EchoTool()
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_echo_route(OverlapPolicy(running="cancel"))), channel)
    serve_tool(monkeypatch, agent)

    mid = await _accept("hi", "P1")
    await _settle()

    assert order == ["watch-exit", "persist"]  # the outcome is written after the watch tears down
    record = await _record(mid)
    assert record.answer == "echo: hi"
    assert [n.message for n in channel.sends] == ["echo: hi"]  # delivery spawned, not orphaned
