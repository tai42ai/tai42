"""The conversion of the files of a turn a route brought, on a REAL Postgres and Redis.

The route's lines decide what the agent gets and its template's do not apply, on a route with no line too; the
session's other turns use the template's. The one call runs under the route's key over the input's files and its missed
lines'. The turn's end during it, a newer message's stop among them, ends the tool, hands nothing and leaves the
message owed. The message's working sign is on from before the conversion to the turn's end.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import pytest
from tai42_contract.agent_kinds import KindEvent, ResolvedInput, SessionRuntime
from tai42_contract.conversations import ROUTE_KIND, ConversationRoute
from tai42_contract.interactions import MEDIA_ROUTE_PREFIX, MediaItem, MediaKind
from tai42_contract.media_formats import ConversionLine
from tai42_contract.sessions import AGENT_TEMPLATE_KIND, AgentTemplateOwnership, SessionInput
from tai42_kit.time_testing import wait_reached
from tai42_kit.utils.state_context import state_context
from tests.operations.sessions._kinds import kind_events

from tai42_skeleton.conversations import working_signal
from tai42_skeleton.conversations.cache import get_conversations_manager
from tai42_skeleton.conversations.models import ConversationRecord
from tai42_skeleton.conversations.route_turn import RouteTurns
from tai42_skeleton.media_formats import convert
from tai42_skeleton.media_formats.convert import ConvertingPlace
from tai42_skeleton.operations.sessions import close_session, input_seam, stop_session
from tai42_skeleton.operations.sessions.input_seam import deliver_input
from tai42_skeleton.operations.sessions.session_acts import stop_input
from tai42_skeleton.sessions import route_turn
from tai42_skeleton.sessions.actor import turns
from tai42_skeleton.sessions.input_shaping import ShapedInput, ShapedLine
from tai42_skeleton.sessions.template_store import agent_template_store

from .._fakes.caller_identity import caller_identity
from ..conversations.conftest import _channel_route
from ..conversations.thread_records import client_record
from ..media_formats._converting import PDF, TEXT, TO_TEXT
from ._converting_world import PRINCIPAL, ConvertCall, Converting, converting_world
from .conftest import (
    SESSIONS_DOOR,
    SentReplies,
    SessionWorld,
    call_held_between,
    moment_past,
    until_commands_done,
    walked,
)

pytestmark = pytest.mark.integration

_MESSAGE, _NEWER = "m-1", "m-2"
_PDF_TO_MARKDOWN = ConversionLine(from_format=PDF, to_format="text/markdown")
_CSV_TO_TEXT = ConversionLine(from_format="text/csv", to_format=TEXT)


@pytest.fixture
async def converting(world: SessionWorld, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Converting]:
    async with converting_world(world, monkeypatch) as served:
        yield served


async def _delivered(
    session_id: str, *media_ids: str, message_id: str = _MESSAGE, route: str = "line", text: str = "see the file"
) -> str:
    """The input id of the message ``route`` delivered with the files."""
    reply_to = {"route": route, "address": "alice", "message_id": message_id, "inbound_kind": "message"}
    with state_context(SESSIONS_DOOR):
        answer = await deliver_input(
            session_id, SessionInput(text=text, attachments=list(media_ids)), reply_to=reply_to
        )
    return str(answer["input_id"])


async def _turns_ended(world: SessionWorld, session_id: str, count: int = 1) -> None:
    await world.until_event(session_id, "turn.ended", count=count)
    await until_commands_done(world, session_id, "input", count=count)


def _held_tool(converting: Converting) -> tuple[asyncio.Event, asyncio.Event]:
    """Have the converting tool wait: the event set as it is called, and the one that lets it answer."""
    begun, released = asyncio.Event(), asyncio.Event()
    converting.answer = call_held_between(begun, released, converting.answer)
    return begun, released


def _by_the_route(lines: list[ConversionLine], *media_ids: str, owner: str, runs_as: str = PRINCIPAL) -> ConvertCall:
    """The one call of a turn the route ``line`` brought."""
    return ConvertCall(ConvertingPlace(ROUTE_KIND, "line"), lines, owner, list(media_ids), runs_as)


# -- Whose lines ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("route_lines", "template_lines", "converted"),
    [
        pytest.param([TO_TEXT], [_PDF_TO_MARKDOWN], True, id="both name the format"),
        pytest.param([], [TO_TEXT], False, id="the template alone, the route has no line"),
        pytest.param([_CSV_TO_TEXT], [TO_TEXT], False, id="the template alone, the route names another"),
        pytest.param([TO_TEXT], [], True, id="the route alone"),
        pytest.param([], [], False, id="neither"),
    ],
)
async def test_the_route_s_lines_decide_what_the_agent_gets_and_the_template_s_never_do(
    converting: Converting,
    replies: SentReplies,
    route_lines: list[ConversionLine],
    template_lines: list[ConversionLine],
    converted: bool,
) -> None:
    world = converting.world
    world.route_turns.conversions = route_lines
    session_id = await world.opened(agent=await world._agent(conversions=template_lines))
    replies.session_id = session_id
    media_id = await converting.upload()

    await _delivered(session_id, media_id)
    await _turns_ended(world, session_id)

    owner = world.route_turns.route_owner
    assert converting.calls == ([_by_the_route(route_lines, media_id, owner=owner)] if route_lines else [])
    (handed,) = world.kind.inputs
    (placed,) = handed.attachments
    assert (placed.path, placed.conversion_error) == (".inbox/1/report.pdf", None)
    result = None if placed.converted is None else (placed.converted.path, placed.converted.media_type)
    assert result == ((".inbox/1/report.txt", TEXT) if converted else None)
    assert set((await converting.meta(media_id)).converted) == ({TEXT} if converted else set())


async def test_a_person_s_next_turn_on_the_session_uses_the_template_s_lines(
    converting: Converting, replies: SentReplies
) -> None:
    world = converting.world
    session_id = await world.opened(agent=converting.agent)
    replies.session_id = session_id
    from_the_route, from_a_person = await converting.upload(), await converting.upload()

    await _delivered(session_id, from_the_route)
    await _turns_ended(world, session_id)
    assert converting.calls == []
    await converting.send(session_id, from_a_person)
    await _turns_ended(world, session_id, 2)

    place = ConvertingPlace(AGENT_TEMPLATE_KIND, converting.agent)
    assert converting.calls == [ConvertCall(place, [TO_TEXT], PRINCIPAL, [from_a_person], PRINCIPAL)]
    assert await converting.outcome(from_the_route) is None


async def test_each_turn_runs_the_tool_of_its_place_s_owner_and_a_failure_names_that_place(
    converting: Converting, replies: SentReplies, caplog: pytest.LogCaptureFixture
) -> None:
    async def locked(_source: str) -> str:
        raise ValueError("the file is locked")

    world = converting.world
    for owner in ("alice", "bob"):
        await converting.serve(f"{converting.tool}_{owner}", owner)
    converting.answer = locked
    world.route_turns.conversions, world.route_turns.route_owner = [TO_TEXT], "alice"
    await agent_template_store().set_ownership(converting.agent, AgentTemplateOwnership(owner="bob"))
    session_id = await world.opened(agent=converting.agent)
    replies.session_id = session_id
    from_the_route, from_a_person = await converting.upload(), await converting.upload()

    with caplog.at_level(logging.WARNING, logger=convert.__name__):
        await _delivered(session_id, from_the_route)
        await _turns_ended(world, session_id)
        await converting.send(session_id, from_a_person)
        await _turns_ended(world, session_id, 2)

    outcomes = [await converting.outcome(media_id) for media_id in (from_the_route, from_a_person)]
    assert [None if outcome is None else outcome.tool for outcome in outcomes] == [
        f"{converting.tool}_alice",
        f"{converting.tool}_bob",
    ]
    by_route, by_template = [record.getMessage() for record in caplog.records if record.name == convert.__name__]
    failed = "has a file that was not converted: media"
    assert by_route.startswith(f"media conversion: the route line {failed} {from_the_route}")
    assert by_template.startswith(f"media conversion: the agent {converting.agent} {failed} {from_a_person}")


async def test_the_one_call_runs_under_the_route_s_key_over_the_added_files_and_those_of_the_missed_lines(
    converting: Converting, replies: SentReplies, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def rebuilt(key: str) -> Any:
        return caller_identity(key, owner="bob")

    monkeypatch.setattr(input_seam, "acting_key", lambda: "key-1")
    monkeypatch.setattr(turns, "rebuild_execution_identity", rebuilt)
    world = converting.world
    own = await converting.upload()
    added, missed = await converting.held_by_a_hook(), await converting.held_by_a_hook()
    world.route_turns.conversions = [TO_TEXT]
    world.route_turns.injected = ShapedInput(
        text="see the files",
        attachments=[own, added],
        unseen=[ShapedLine(role="user", content="an earlier file", attachments=[missed])],
    )
    session_id = await world.opened(agent=converting.agent)
    replies.session_id = session_id

    await _delivered(session_id, own)
    await _turns_ended(world, session_id)

    owner = world.route_turns.route_owner
    assert converting.calls == [_by_the_route([TO_TEXT], own, added, missed, owner=owner, runs_as="bob")]
    assert [principal for _, principal in converting.ran] == ["bob"] * 3


# -- The turn's end during the conversion --------------------------------------


async def _stopped(session_id: str, _input_id: str) -> None:
    await stop_session(session_id)


async def _force_closed(session_id: str, _input_id: str) -> None:
    await close_session(session_id, force=True)


async def _expired(session_id: str, _input_id: str) -> None:
    await moment_past(session_id, "expires_at")
    await walked(session_id)


async def _overtaken(session_id: str, input_id: str) -> None:
    await stop_input(session_id, input_id, _NEWER)


@pytest.mark.parametrize(
    "end",
    [
        pytest.param(_stopped, id="stop"),
        pytest.param(_force_closed, id="forced-close"),
        pytest.param(_expired, id="expiry"),
        pytest.param(_overtaken, id="newer-message"),
    ],
)
async def test_the_turn_s_end_during_its_conversion_hands_nothing_and_answers_nothing(
    converting: Converting,
    replies: SentReplies,
    caplog: pytest.LogCaptureFixture,
    end: Callable[[str, str], Awaitable[None]],
) -> None:
    world = converting.world
    world.route_turns.conversions = [TO_TEXT]
    begun, _ = _held_tool(converting)
    session_id = await world.opened(agent=converting.agent)
    replies.session_id = session_id
    media_id = await converting.upload()
    input_id = await _delivered(session_id, media_id)
    await wait_reached(begun, "the conversion of the file")

    await end(session_id, input_id)
    (ended,) = await world.until_event(session_id, "turn.ended")
    await until_commands_done(world, session_id, "input")

    assert ended.data["stopped"] is True
    (opened,) = world.route_turns.opened
    assert (opened.signs_started, opened.handed) == (1, False)
    assert world.route_turns.taken_back == [_MESSAGE]
    assert world.kind.inputs == []
    assert replies.sent == []
    assert await converting.outcome(media_id) is None
    assert await world.events_named(session_id, "error") == []
    assert [record.getMessage() for record in caplog.records if record.name == convert.__name__] == []


async def test_a_newer_message_drops_an_input_whose_turn_has_not_started_with_no_conversion_begun(
    converting: Converting, replies: SentReplies
) -> None:
    world = converting.world
    world.route_turns.conversions = [TO_TEXT]
    session_id = await world.opened(agent=converting.agent)
    replies.session_id = session_id
    await world.turn_held(session_id, "from a person")
    media_id = await converting.upload()
    input_id = await _delivered(session_id, media_id)

    await _overtaken(session_id, input_id)
    (dropped,) = await world.until_event(session_id, "input.dropped")
    world.kind.hold_turn.set()
    await _turns_ended(world, session_id)
    await until_commands_done(world, session_id, "input", count=2)

    assert (dropped.data["input_id"], dropped.data["cause"]) == (input_id, "superseded")
    assert [media_id for call in converting.calls for media_id in call.media_ids] == []
    assert (converting.ran, replies.sent) == ([], [])
    assert await converting.outcome(media_id) is None


# -- On the route's own side: the message owed, its working sign ---------------


class _Indicator:
    """A channel's working indicator: ``shown`` at its first showing, ``cleared`` as it is taken off."""

    def __init__(self) -> None:
        self.shown = asyncio.Event()
        self.cleared = asyncio.Event()

    async def signal_working(
        self,
        *,
        recipient: str,
        sender_identity: str | None = None,
        medium_message_id: str | None = None,
        active: bool = True,
    ) -> None:
        (self.shown if active else self.cleared).set()


class _RouteLine:
    """A stored route to one session and a participant's thread on it, its turns opened by the conversations bridge."""

    def __init__(self, route: ConversationRoute, session_id: str) -> None:
        self.route = route
        self.session_id = session_id
        self._thread = f"bridge:{route.route_name}:alice"

    async def convert_by(self, *lines: ConversionLine) -> None:
        """Store the route with ``lines``."""
        self.route = self.route.model_copy(update={"conversions": list(lines)})
        await get_conversations_manager().put_route(self.route)

    async def deliver(self, *media_ids: str, text: str) -> str:
        """A participant's message with the files, stored and handed to the session; its id."""
        message_id = uuid.uuid4().hex
        now = time.time()
        files = [MediaItem(kind=MediaKind.DOCUMENT, url=f"{MEDIA_ROUTE_PREFIX}{media_id}") for media_id in media_ids]
        record = client_record(
            message_id,
            now,
            status="silent",
            target=("session", self.session_id),
            target_action="none",
            route_name=self.route.route_name,
            thread_id=self._thread,
            our_identity=self.route.our_identity,
            inbound_text=text,
            inbound_attachments=files or None,
            reply_pending=True,
        )
        await get_conversations_manager().records.create_record(record, route=self.route)
        await _delivered(self.session_id, *media_ids, message_id=message_id, route=self.route.route_name, text=text)
        return message_id

    async def record(self, message_id: str) -> ConversationRecord:
        """The message's record as the store holds it."""
        record = await get_conversations_manager().records.get_record(message_id)
        assert record is not None
        return record


@pytest.fixture
async def line(
    converting: Converting, replies: SentReplies, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[_RouteLine]:
    """A route that converts PDF to Text, to a new session of the converting agent."""
    session_id = await converting.world.opened(agent=converting.agent)
    replies.session_id = session_id
    route = _channel_route(f"line-{uuid.uuid4().hex}", target_kind="session")
    served = _RouteLine(route.model_copy(update={"target_name": session_id}), session_id)
    await served.convert_by(TO_TEXT)
    monkeypatch.setattr(route_turn, "_hooks", RouteTurns())
    yield served
    await get_conversations_manager().delete_route(route.route_name)


async def test_a_message_stopped_during_its_conversion_stays_owed_and_its_file_is_converted_in_the_next_turn(
    converting: Converting, replies: SentReplies, line: _RouteLine
) -> None:
    world = converting.world
    begun, released = _held_tool(converting)
    media_id = await converting.upload()
    stopped = await line.deliver(media_id, text="see the file")
    await wait_reached(begun, "the conversion of the file")
    await stop_session(line.session_id)
    await _turns_ended(world, line.session_id)

    record = await line.record(stopped)
    assert (record.target_action, record.reply_pending) == ("none", False)
    assert world.kind.inputs == []
    assert replies.sent == []

    released.set()
    await line.deliver(text="did you read it?")
    await _turns_ended(world, line.session_id, 2)

    (handed,) = world.kind.inputs
    assert handed.text == "did you read it?"
    (missed,) = handed.unseen
    (file,) = missed.attachments
    assert missed.content == "see the file"
    assert file.converted is not None, file.conversion_error
    assert (file.path, file.converted.path) == (".inbox/2/report.pdf", ".inbox/2/report.txt")
    assert [call.media_ids for call in converting.calls] == [[media_id], [media_id]]
    assert await converting.result(media_id) == b"the text"


@pytest.fixture
def indicator(monkeypatch: pytest.MonkeyPatch) -> _Indicator:
    """The working indicator every route's channel advertises."""
    shown = _Indicator()
    monkeypatch.setattr(working_signal, "signal_channel", lambda _channel, _run_id: (shown, 25.0))
    return shown


@pytest.fixture
def signs(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The message of each working sign started, in order."""
    started: list[str] = []
    start = working_signal.start_turn

    def noted(record: ConversationRecord, route: ConversationRoute) -> None:
        started.append(record.message_id)
        start(record, route)

    monkeypatch.setattr(working_signal, "start_turn", noted)
    return started


def _failing_turn(rt: SessionRuntime, turn_input: ResolvedInput) -> AsyncIterator[KindEvent]:
    return kind_events(then=RuntimeError("the engine broke"))


@pytest.mark.parametrize("end", ["answered", "failed", "stopped"])
async def test_the_working_sign_is_on_while_the_file_is_converted_and_ends_with_the_turn(
    converting: Converting, line: _RouteLine, indicator: _Indicator, signs: list[str], end: str
) -> None:
    world = converting.world
    if end == "failed":
        world.kind.turn = _failing_turn
    begun, released = _held_tool(converting)
    message_id = await line.deliver(await converting.upload(), text="see the file")
    await wait_reached(begun, "the conversion of the file")
    await wait_reached(indicator.shown, "the working sign")
    assert (signs, indicator.cleared.is_set()) == ([message_id], False)

    if end == "stopped":
        await stop_session(line.session_id)
    else:
        released.set()
    await _turns_ended(world, line.session_id)

    await wait_reached(indicator.cleared, "the working sign's end")
    assert not working_signal.has_loop(message_id)
    assert signs == [message_id]
    handed = "none" if end == "stopped" else "started"
    assert (await line.record(message_id)).target_action == handed


async def test_the_working_sign_is_on_before_the_files_of_a_route_with_no_line_are_placed(
    converting: Converting,
    line: _RouteLine,
    indicator: _Indicator,
    signs: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    placing, released = asyncio.Event(), asyncio.Event()
    monkeypatch.setattr(turns, "resolve_attachments", call_held_between(placing, released, turns.resolve_attachments))
    await line.convert_by()
    message_id = await line.deliver(await converting.upload(), text="see the file")
    await wait_reached(placing, "the placing of the file")
    await wait_reached(indicator.shown, "the working sign")
    assert (signs, indicator.cleared.is_set()) == ([message_id], False)

    released.set()
    await _turns_ended(converting.world, line.session_id)

    await wait_reached(indicator.cleared, "the working sign's end")
    assert signs == [message_id]
    assert converting.calls == []
