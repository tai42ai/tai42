"""A session's reply to an address goes out through the one sender the app sets; none set is an error.

A reply's text is the session's own words and names the session; the turn it answers is named only by a text of a
route-delivered input's turn; a catalogue line names neither. An input's turn answers to the address its ``reply_to``
names, of a message's or an event's kind."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import cast

import pytest

from tai42_skeleton.sessions import address_reply
from tai42_skeleton.sessions.actor.address_replies import input_address, send_turn_final
from tai42_skeleton.sessions.actor.held import HeldSession, RunningTurn, TurnAddress
from tai42_skeleton.sessions.address_reply import SessionReply, send_address_reply, set_address_reply_sender
from tai42_skeleton.sessions.inputs import InputRecord
from tai42_skeleton.sessions.log import LoggedEvent

_REPLY = SessionReply(
    reply_id="session-s1-7",
    route_name="line",
    address="+15550002222",
    text="hi",
    inbound_kind="message",
    session_id="s1",
)


async def test_a_reply_goes_out_through_the_sender_the_app_set(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(address_reply, "_sender", None)
    sent: list[SessionReply] = []

    async def sender(reply: SessionReply) -> None:
        sent.append(reply)

    set_address_reply_sender(sender)
    await send_address_reply(_REPLY)

    assert sent == [_REPLY]


async def test_a_reply_with_no_sender_set_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(address_reply, "_sender", None)

    with pytest.raises(RuntimeError, match="session reply session-s1-7 has no sender"):
        await send_address_reply(_REPLY)


def test_a_reply_carries_its_text_or_a_line_exactly_one() -> None:
    with pytest.raises(ValueError, match="exactly one"):
        SessionReply(
            reply_id="r",
            route_name="line",
            address="+1",
            text="hi",
            inbound_kind="message",
            line="error",
            session_id="s1",
        )


def test_a_text_names_the_session_whose_words_it_is() -> None:
    with pytest.raises(ValueError, match="names the session"):
        SessionReply(
            reply_id="r", route_name="line", address="+1", text="hi", inbound_kind="message", turn_message_id="m-1"
        )


@pytest.mark.parametrize(
    "fields",
    [
        pytest.param({"session_id": "s1"}, id="a session"),
        pytest.param({"structured": {"k": 1}}, id="a structured output"),
    ],
)
def test_a_catalogue_line_names_no_session_and_carries_no_structured_output(fields: dict[str, object]) -> None:
    with pytest.raises(ValueError, match="names no session"):
        SessionReply(
            reply_id="r",
            route_name="line",
            address="+1",
            text=None,
            inbound_kind="message",
            line="error",
            **fields,  # type: ignore[arg-type]
        )


def test_a_catalogue_line_names_the_message_whose_input_it_answers() -> None:
    line = SessionReply(
        reply_id="r",
        route_name="line",
        address="+1",
        text=None,
        inbound_kind="message",
        line="error",
        turn_message_id="m-1",
    )

    assert line.turn_message_id == "m-1"


def _final(text: str) -> LoggedEvent:
    return LoggedEvent(session_id="s1", seq=7, turn=2, at=datetime.now(UTC), event="message.final", data={"text": text})


@pytest.mark.parametrize(
    ("address", "turn_message_id"),
    [
        pytest.param(
            TurnAddress(route="line", address="+1", inbound_kind="message", message_id="m-1"),
            "m-1",
            id="an input's turn",
        ),
        pytest.param(
            TurnAddress(route="line", address="+1", inbound_kind="event", message_id="e-1"),
            "e-1",
            id="an event's input's turn",
        ),
        pytest.param(
            TurnAddress(route="line", address="+1", inbound_kind="message", engine=True),
            None,
            id="an engine-originated turn",
        ),
    ],
)
async def test_a_turn_s_final_is_sent_as_the_session_s_own_words(
    monkeypatch: pytest.MonkeyPatch, address: TurnAddress, turn_message_id: str | None
) -> None:
    sent: list[SessionReply] = []

    async def sender(reply: SessionReply) -> None:
        sent.append(reply)

    monkeypatch.setattr(address_reply, "_sender", sender)
    held = cast("HeldSession", SimpleNamespace(session_id="s1"))
    turn = cast("RunningTurn", SimpleNamespace(address=address, answered=False, principal="usr-alice"))

    await send_turn_final(held, turn, _final("woke up"))

    assert sent == [
        SessionReply(
            reply_id="session-s1-7",
            route_name="line",
            address="+1",
            text="woke up",
            inbound_kind=address.inbound_kind,
            engine_originated=address.engine,
            session_id="s1",
            turn_message_id=turn_message_id,
        )
    ]


def _input_from(inbound_kind: str) -> InputRecord:
    return InputRecord(
        input_id="i1",
        session_id="s1",
        received_at=datetime.now(UTC),
        text="hi",
        attachments=[],
        door="channel:stub",
        key=None,
        reply_to={"route": "line", "address": "+1", "message_id": "e-1", "inbound_kind": inbound_kind},
        turn=2,
    )


def test_an_input_whose_reply_to_names_an_event_answers_to_an_address_of_the_event_kind() -> None:
    assert input_address(_input_from("event")) == TurnAddress(
        route="line", address="+1", inbound_kind="event", message_id="e-1"
    )


def test_an_input_whose_reply_to_names_any_other_kind_is_refused_naming_the_kind() -> None:
    with pytest.raises(ValueError, match="input i1's reply_to names the inbound kind 'reaction'"):
        input_address(_input_from("reaction"))
