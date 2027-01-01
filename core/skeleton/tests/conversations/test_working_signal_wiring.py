"""The working-signal loop wired into the real turn and delivery seams.

Proves the ends of a turn's loop against the ACTUAL functions the doors run: the target seam
(``target._target_outcome``) starts the loop for the intake record once a target will run, so a
queued turn and a manual-mode thread show nothing; the turn's end stops it on every outcome, and
``_deliver_channel`` stops it the instant the answer is about to send. The sign of a message a session took runs from
the opened turn's own step to the turn's end or its take-back, the record owing no reply from there; the handing
starts none.
"""

from __future__ import annotations

import asyncio
import contextlib
import time

import pytest
from tai42_contract.conversations import ConversationRoute, channel_door
from tai42_kit.time_testing import WAIT_TIMEOUT_S, park_until, poll_until, wait_reached

from tai42_skeleton.app import instance as instance_module
from tai42_skeleton.conversations import delivery_channel as delivery_channel_module
from tai42_skeleton.conversations import turn as turn_module
from tai42_skeleton.conversations import working_signal
from tai42_skeleton.conversations.caps import TurnCaps
from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus
from tai42_skeleton.conversations.route_turn import RouteTurns
from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.conversations.turn import intake as intake_module
from tai42_skeleton.conversations.turn import schedule as schedule_module
from tai42_skeleton.sessions.route_turn import OpenedRouteTurn
from tai42_skeleton.tools.binding import UnknownToolError

from .conftest import (
    DeclaresNoRunKind,
    EchoTool,
    FakeChannel,
    FakeManager,
    _channel_route,
    _settle,
    _store,
    _wire,
    _wire_tool,
    create_record,
    echo,
    fixed_settings,
    opened_route_turn,
    serve_tool,
)
from .delivery_harness import no_grace_timers
from .session_route_wiring import delivered_message, session_route, stored_record, turn_opening, wire_session_route
from .thread_records import THREAD_BASE_EPOCH, seed


class _SignalChannel:
    """A channel that advertises a vendor indicator and records each ``signal_working`` frame."""

    working_signal_expiry_seconds = 25.0

    def __init__(self) -> None:
        self.calls: list[tuple[bool, str, str | None]] = []
        self.asserted = asyncio.Event()
        self.cleared = asyncio.Event()

    async def signal_working(self, *, recipient, sender_identity=None, medium_message_id=None, active=True) -> None:
        self.calls.append((active, recipient, medium_message_id))
        (self.asserted if active else self.cleared).set()


class _SignalChannels:
    def __init__(self, channel: _SignalChannel) -> None:
        self._channel = channel

    def get(self, name: str) -> _SignalChannel:
        return self._channel


class _NoTools(DeclaresNoRunKind):
    """A tool registry holding no tool: a tool target's name resolves to itself."""

    async def get_tool(self, key: str) -> object:
        raise UnknownToolError(key)


class _SignalApp:
    """The app a tool turn reaches: the signal channel, no registered tool, off the serving loop."""

    def __init__(self, channel: _SignalChannel) -> None:
        self.channels = _SignalChannels(channel)
        self.tools = _NoTools()

    def on_serving_loop(self) -> bool:
        return False


def _answered_channel_record(message_id: str, answer: str) -> ConversationRecord:
    now = time.time()
    return ConversationRecord(
        message_id=message_id,
        route_name="line",
        door="channel:twilio",
        thread_id=f"bridge:line:{message_id}",
        client_address="+15550002222",
        our_identity="+15550001111",
        provider_message_id="PID-DELIVER",
        origin="client",
        inbound_text="ask",
        answer_status="answered",
        answer=answer,
        delivery_status=DeliveryStatus.PENDING_DELIVERY,
        created_at=now,
        updated_at=now,
    )


async def test_the_target_seam_starts_the_working_signal_for_the_intake_record(conversations_env, monkeypatch):
    # The single target seam every door's turn runs through must start the loop with the intake
    # record — proven against the REAL turn driven by a real accept.
    started: list[ConversationRecord] = []
    routes: list[ConversationRoute] = []

    def _start_turn(record: ConversationRecord, route: ConversationRoute) -> None:
        started.append(record)
        routes.append(route)

    monkeypatch.setattr(working_signal, "start_turn", _start_turn)

    channel = FakeChannel()
    route = _channel_route(target_kind="tool")
    _wire(monkeypatch, FakeManager(route), channel)
    _wire_tool(monkeypatch, echo)

    message_id = await turn_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "hi",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()

    assert [r.message_id for r in started] == [message_id]
    assert started[0].door == channel_door("twilio")
    assert started[0].provider_message_id == "PID1"
    assert routes == [route]


class _ToolAwaitingTheIndicator(EchoTool):
    """Holds its answer until the channel shows the indicator, so the loop asserts while the target runs."""

    def __init__(self, channel: _SignalChannel) -> None:
        super().__init__()
        self._channel = channel

    async def answer(self, message: str) -> str:
        await park_until(self._channel.asserted)
        return await super().answer(message)


async def _accept_hi() -> str:
    return await turn_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "hi",
        "PID1",
        medium_message_id="M-1",
        reply_to_medium_message_id=None,
    )


async def test_a_queued_turn_shows_no_indicator_until_it_is_admitted(conversations_env, monkeypatch):
    # One concurrency slot, held by another thread's turn: the accepted turn waits at the gate and
    # nothing is produced for its user, so no indicator shows until the gate admits it.
    monkeypatch.setenv("CONVERSATIONS_MAX_CONCURRENT_TURNS", "1")
    caps = TurnCaps(fixed_settings(ConversationsSettings()))
    monkeypatch.setattr(intake_module, "get_turn_caps", lambda: caps)
    signal_channel = _SignalChannel()
    monkeypatch.setattr(instance_module, "_app", _SignalApp(signal_channel))
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="tool")), FakeChannel())
    agent = _ToolAwaitingTheIndicator(signal_channel)
    serve_tool(monkeypatch, agent)

    holding = asyncio.Event()
    release = asyncio.Event()

    async def _other_threads_turn() -> None:
        caps.reserve_thread_slot("other-thread")
        async with caps.run_reserved("other-thread"):
            holding.set()
            await park_until(release)

    other = asyncio.create_task(_other_threads_turn())
    try:
        await wait_reached(holding, "the other thread's turn")
        message_id = await _accept_hi()
        await poll_until(lambda: bool(caps._gate._waiters))
        assert len(caps._gate._waiters) == 1  # the turn stands at the gate

        assert signal_channel.calls == []
        assert not working_signal.has_loop(message_id)
    finally:
        release.set()
        await other
        await _settle()

    # Admitted, its target ran: the indicator showed, and the turn's end cleared it.
    await asyncio.wait_for(signal_channel.cleared.wait(), WAIT_TIMEOUT_S)
    frames = [active for active, _, _ in signal_channel.calls]
    assert frames[0] is True
    assert frames[-1] is False
    assert all(frames[:-1])
    # Every frame names the message the intake stored as the conversation's newest inbound.
    assert {medium_message_id for _, _, medium_message_id in signal_channel.calls} == {"M-1"}
    assert agent.calls == [("hi", "bridge:line:+15550002222")]


async def test_a_manual_mode_thread_shows_no_indicator(conversations_env, monkeypatch):
    # A thread in manual mode runs no target and produces no reply: no loop runs and no frame is sent.
    signal_channel = _SignalChannel()
    monkeypatch.setattr(instance_module, "_app", _SignalApp(signal_channel))
    _wire(monkeypatch, FakeManager(_channel_route(initial_mode="manual", target_kind="tool")), FakeChannel())
    tool = EchoTool()
    serve_tool(monkeypatch, tool)

    message_id = await _accept_hi()
    await _settle()

    assert tool.calls == []
    assert not working_signal.has_loop(message_id)
    assert signal_channel.calls == []


@pytest.mark.usefixtures(no_grace_timers.__name__)
async def test_deliver_channel_stops_the_records_working_signal_loop(conversations_env, monkeypatch):
    # A real loop is refreshing the record's indicator; the REAL _deliver_channel must cancel it
    # before the answer sends, so the loop stops and is evicted from the registry.
    signal_channel = _SignalChannel()
    monkeypatch.setattr(instance_module, "_app", _SignalApp(signal_channel))

    send_channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="tool")), send_channel)
    store = _store()
    record = _answered_channel_record("m-deliver", "hello")
    await create_record(store, record)

    working_signal.start_turn(record, _channel_route())
    task = working_signal._SIGNALS[record.message_id].task
    assert task is not None
    # Let the loop assert once and settle onto its (real, long) refresh sleep.
    await poll_until(lambda: bool(signal_channel.calls))
    assert [c[0] for c in signal_channel.calls] == [True]

    stored = await store.get_record(record.message_id)
    assert stored is not None
    await delivery_channel_module._deliver_channel(store, stored, "worker-1", store.settings)

    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert task.cancelled()
    assert not working_signal.has_loop(record.message_id)
    # The answer really went out through the delivery path, and the loop cleared its indicator once.
    assert [n.message for n in send_channel.sends] == ["hello"]
    assert signal_channel.calls[-1][0] is False


def _finished_turn(outcome: str) -> asyncio.Future:
    future: asyncio.Future = asyncio.get_running_loop().create_future()
    if outcome == "cancelled":
        future.cancel()
    elif outcome == "failed":
        future.set_exception(RuntimeError("the turn crashed"))
    else:
        status = DeliveryStatus.SILENT if outcome == "silent" else DeliveryStatus.PENDING_DELIVERY
        record = _answered_channel_record("m-turn", "hello").model_copy(update={"delivery_status": status})
        future.set_result(record)
    return future


@pytest.mark.parametrize("outcome", ["cancelled", "failed", "silent", "answered"])
async def test_the_turns_end_stops_its_working_signal_on_every_outcome(outcome, monkeypatch):
    stopped: list[str] = []
    monkeypatch.setattr(working_signal, "stop", stopped.append)
    monkeypatch.setattr(schedule_module, "spawn_delivery", lambda message_id: None)
    monkeypatch.setattr(schedule_module, "_spawn_intake_resolution", lambda message_id: None)

    schedule_module._spawn_delivery_on_success(_finished_turn(outcome), "m-turn")  # type: ignore[arg-type]

    assert stopped == ["m-turn"]


async def _session_turn_signalling(conversations_env, monkeypatch) -> tuple[_SignalChannel, OpenedRouteTurn]:
    """A session's turn opened on the message ``m1`` of its route, its sign started and the indicator shown."""
    conversations_env.seed_route("line")
    wire_session_route(monkeypatch, session_route())
    signal_channel = _SignalChannel()
    monkeypatch.setattr(instance_module, "_app", _SignalApp(signal_channel))
    await seed(delivered_message("m1", THREAD_BASE_EPOCH))
    opened = await opened_route_turn(turn_opening("m1"))
    assert not working_signal.has_loop("m1")

    opened.start_sign()

    await wait_reached(signal_channel.asserted, "the session's turn shown")
    return signal_channel, opened


async def test_handing_a_session_s_turn_starts_no_indicator(conversations_env, monkeypatch):
    conversations_env.seed_route("line")
    wire_session_route(monkeypatch, session_route())
    signal_channel = _SignalChannel()
    monkeypatch.setattr(instance_module, "_app", _SignalApp(signal_channel))
    await seed(delivered_message("m1", THREAD_BASE_EPOCH))
    opened = await opened_route_turn(turn_opening("m1"))

    await opened.hand()

    assert not working_signal.has_loop("m1")
    await _settle()
    assert signal_channel.calls == []


async def test_handing_a_session_s_turn_leaves_its_running_indicator_as_it_is(conversations_env, monkeypatch):
    signal_channel, opened = await _session_turn_signalling(conversations_env, monkeypatch)
    running = working_signal._SIGNALS["m1"]

    await opened.hand()

    assert working_signal._SIGNALS["m1"] is running
    await _settle()
    assert [active for active, _, _ in signal_channel.calls] == [True]
    working_signal.stop("m1")
    await wait_reached(signal_channel.cleared, "the indicator cleared")


async def test_a_session_s_turn_on_a_route_with_the_indicator_off_shows_nothing(conversations_env, monkeypatch):
    conversations_env.seed_route("line")
    wire_session_route(monkeypatch, session_route().model_copy(update={"working_signal_max_seconds": 0}))
    signal_channel = _SignalChannel()
    monkeypatch.setattr(instance_module, "_app", _SignalApp(signal_channel))
    await seed(delivered_message("m1", THREAD_BASE_EPOCH))
    opened = await opened_route_turn(turn_opening("m1"))

    opened.start_sign()

    assert not working_signal.has_loop("m1")
    await _settle()
    assert signal_channel.calls == []


@pytest.mark.parametrize("handed", [True, False], ids=["handed", "not handed"])
@pytest.mark.parametrize("end", ["settled", "taken back"])
async def test_the_working_signal_runs_while_the_session_s_turn_on_the_message_does(
    conversations_env, monkeypatch, end, handed
):
    signal_channel, opened = await _session_turn_signalling(conversations_env, monkeypatch)
    if handed:
        await opened.hand()
    assert working_signal.has_loop("m1")
    assert (await stored_record("m1")).reply_pending is True

    if end == "settled":
        await RouteTurns().settle("m1", [])
    else:
        await RouteTurns().take_back("m1")

    await wait_reached(signal_channel.cleared, "the indicator cleared")
    assert not working_signal.has_loop("m1")
    assert (await stored_record("m1")).reply_pending is False
