"""What a turn sends to the address it answers to, each sent after the event it answers is committed.

An input's turn answers to its input's ``reply_to``; an engine-originated turn to the route's key the record's
``origin`` names; any other turn to no address. Each of the turn's own ``message.final`` events with a text is sent as
it is written; a work's goes to no address. The command of an input with a ``reply_to``, and of an engine turn with
such an ``origin``, is done after what it owes the address is sent: its dropped input's ``unavailable`` line, or each
of its turn's own finals and, for an input whose turn sent none, the ``error`` line — none where a route's stop named
the input, and none where the turn was stopped before its kind ran, its message owed to the thread's next turn. An
engine turn owes nothing where it sends none. A command taken and not done once its turn ended or its input was
dropped is finished so: by the holder that ran the turn, with what is still owed, or by the next one, every reply of
it sent again — a reply's delivery already made is read as made. A turn the next holder holds open has each final it
wrote sent again at the hold. The jq of a reply reads the account the turn acted as in ``$current_user``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

from pydantic import JsonValue
from tai42_contract.sessions import SessionRecord
from tai42_kit.utils.data.jq_util import current_user_of_record

from tai42_skeleton.sessions.actor.held import HeldSession, RunningTurn, TurnAddress
from tai42_skeleton.sessions.address_reply import SessionReply, send_address_reply
from tai42_skeleton.sessions.inputs import InputRecord, read_input
from tai42_skeleton.sessions.log import (
    LoggedEvent,
    input_dropped,
    newest_event,
    turn_finals,
    turn_stopped_before_kind,
)
from tai42_skeleton.sessions.queue import Command, input_stop, pending_command
from tai42_skeleton.sessions.turn_rows import turn_start

if TYPE_CHECKING:
    from tai42_skeleton.sessions.actor.holder import Holder


def input_address(row: InputRecord) -> TurnAddress | None:
    """The address an input's turn answers to: its ``reply_to``, ``None`` for an input from no route."""
    if row.reply_to is None:
        return None
    inbound_kind = row.reply_to["inbound_kind"]
    if inbound_kind not in ("message", "event"):
        raise ValueError(f"input {row.input_id}'s reply_to names the inbound kind {inbound_kind!r}")
    return TurnAddress(
        route=str(row.reply_to["route"]),
        address=str(row.reply_to["address"]),
        inbound_kind=inbound_kind,
        message_id=str(row.reply_to["message_id"]),
    )


def origin_address(record: SessionRecord) -> TurnAddress | None:
    """The address an engine-originated turn answers to: a route's key the record's ``origin`` names, else ``None``.

    The key is the address the route opened the session for, or a linked person's key.
    """
    origin = record.origin
    if origin is None or origin.record.kind != "route":
        return None
    return TurnAddress(route=origin.record.name, address=origin.key, inbound_kind="message", engine=True)


def _final_text(event: LoggedEvent) -> str | None:
    text = event.data.get("text")
    return text if isinstance(text, str) and text.strip() else None


def _final_reply_id(session_id: str, event: LoggedEvent) -> str:
    return f"session-{session_id}-{event.seq}"


async def _send(
    reply_id: str,
    address: TurnAddress,
    *,
    text: str | None,
    line: Literal["unavailable", "error"] | None = None,
    session_id: str | None = None,
    structured: JsonValue = None,
) -> None:
    """Send one reply to ``address``, naming the message it answers: ``session_id``'s text, or a line."""
    await send_address_reply(
        SessionReply(
            reply_id=reply_id,
            route_name=address.route,
            address=address.address,
            text=text,
            inbound_kind=address.inbound_kind,
            line=line,
            engine_originated=address.engine,
            session_id=session_id,
            turn_message_id=address.message_id,
            structured=structured,
        )
    )


async def _send_final(session_id: str, address: TurnAddress, event: LoggedEvent, *, account: str) -> None:
    """Send the final ``event`` of a turn that acted as ``account``, where it carries a text."""
    text = _final_text(event)
    if text is not None:
        reply_id = _final_reply_id(session_id, event)
        with current_user_of_record(account):
            await _send(reply_id, address, text=text, session_id=session_id, structured=event.data.get("structured"))


def _with_text(finals: list[LoggedEvent]) -> list[LoggedEvent]:
    """The turn's own ``finals`` that carry a text, in their order: what its replies are sent from."""
    return [final for final in finals if _final_text(final) is not None]


def reply_ids_of(session_id: str, finals: list[LoggedEvent]) -> list[str]:
    """The ids of the replies a turn's own ``finals`` (oldest first) are sent as, oldest first."""
    return [_final_reply_id(session_id, final) for final in _with_text(finals)]


async def _send_turn_finals(session_id: str, address: TurnAddress, turn: int) -> bool:
    """Send again each own final of ``turn`` the log holds with a text, oldest first; whether there was one."""
    finals = _with_text(await turn_finals(session_id, turn))
    if finals:
        account = (await turn_start(session_id, turn)).account
        for final in finals:
            await _send_final(session_id, address, final, account=account)
    return bool(finals)


async def send_turn_final(held: HeldSession, turn: RunningTurn, event: LoggedEvent) -> None:
    """Send the running turn's own ``message.final`` ``event`` to the address it answers to, where it has one."""
    if turn.address is not None and _final_text(event) is not None:
        await _send_final(held.session_id, turn.address, event, account=turn.principal)
        turn.answered = True


async def resend_resumed_finals(held: HeldSession, turn: RunningTurn) -> None:
    """Send again each own final a lost holder committed of the turn held open, at its hold."""
    if turn.address is not None and await _send_turn_finals(held.session_id, turn.address, turn.number):
        turn.answered = True


async def _send_line(
    session_id: str, row: InputRecord, address: TurnAddress, line: Literal["unavailable", "error"]
) -> None:
    await _send(f"session-{session_id}-input-{row.input_id}", address, text=None, line=line)


async def _answer_input(session_id: str, row: InputRecord, finals_sent: bool | None) -> None:
    """Send what the input's command owes its address: the drop's line, or its turn's finals or the error line.

    A turn whose input a route's stop named owes no error line: its newer message's turn answers. Neither does one
    stopped before its kind ran: the message is owed to the thread's next turn.
    """
    address = input_address(row)
    if address is None:
        return
    if await input_dropped(session_id, row.input_id) is not None:
        await _send_line(session_id, row, address, "unavailable")
        return
    if finals_sent is None:
        finals_sent = row.turn is not None and await _send_turn_finals(session_id, address, row.turn)
    if finals_sent or await input_stop(session_id, row.input_id) is not None:
        return
    if row.turn is not None and await turn_stopped_before_kind(session_id, row.turn):
        return
    await _send_line(session_id, row, address, "error")


async def _answer_engine_turn(held: HeldSession, command: Command) -> None:
    """Send again each own final of the engine turn the command opened, to the record's ``origin``."""
    address = origin_address(held.record)
    if address is None:
        return
    started = await newest_event(held.session_id, "turn.started", frame_id=str(command.payload["frame_id"]))
    if started is None:
        return
    await _send_turn_finals(held.session_id, address, started.turn)


async def finish_answered(holder: Holder, command_id: int, *, finals_sent: bool | None = None) -> None:
    """Send what the command's turn or dropped input owes its address, then mark the command done.

    ``finals_sent`` is said by the holder that ran the turn, its finals sent as they were written: none is sent again,
    and the error line only where none went and one is owed. Unsaid — a lost holder's command —, each final is sent
    again. A command already done is left as it is.
    """
    held = holder.held
    command = await pending_command(held.session_id, command_id)
    if command is None:
        return
    if command.kind == "input":
        await _answer_input(held.session_id, await read_input(str(command.payload["input_id"])), finals_sent)
    elif finals_sent is None:
        await _answer_engine_turn(held, command)
    async with held.fenced() as write:
        await write.done(command.id)


__all__ = [
    "finish_answered",
    "input_address",
    "origin_address",
    "reply_ids_of",
    "resend_resumed_finals",
    "send_turn_final",
]
