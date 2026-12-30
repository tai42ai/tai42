"""The turn of a session-kind route: the message delivered as an input of the session its target names.

An ``agent`` target names an agent template: an address goes to the session the session map gives its key,
opened by the principal of the route's key on the address's first message. A ``session`` target names the one
session every address goes to. The input is handed over as every record's fire is, under the route's door and key,
its ``reply_to`` the route, the sender's address, the message's record and its kind: the session answers there. A
message the turn cannot deliver is the route's failed turn of the address with its cause, its sender answered from the
route's catalogue — ``rejected_unsupported_type`` for its content, ``unavailable`` for every other refusal; a structured
event, which no participant sent, is answered from no catalogue. A message is delivered as the input its record's id
names, so once a session holds that input the turn is the session's, whatever fails after: the record names the session,
and its reply is the session's later replies, each naming the record. The route's working sign ends before the
hand-over: from there the sign is the session's turn's.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from contextlib import AsyncExitStack
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from tai42_contract.conversations import ConversationRoute
from tai42_contract.errors import OperationError
from tai42_contract.interactions import MediaItem
from tai42_contract.ownership import HeldNameGoneError
from tai42_contract.sessions import SessionInput
from tai42_kit.utils.error_text import error_text

from tai42_skeleton.authz.identity import CallerIdentity
from tai42_skeleton.conversations import working_signal
from tai42_skeleton.conversations.models import ConversationRecord
from tai42_skeleton.conversations.thread_ids import thread_address
from tai42_skeleton.conversations.turn.attachment_media import UnservedAttachmentError, served_attachment_ids
from tai42_skeleton.conversations.turn.context import _participant_text
from tai42_skeleton.conversations.turn.outcome import _FailedOutcome, _SilentOutcome, _ToolOutcome
from tai42_skeleton.conversations.turn.overlap import is_message_turn, until_newer_message
from tai42_skeleton.conversations.turn.route_identity import bind_route_turn
from tai42_skeleton.interactions.hand_over import AgentTarget, SessionHandOver, SessionTarget, hand_over
from tai42_skeleton.interactions.media_claims import MediaRefusedError
from tai42_skeleton.operations.sessions.input_seam import input_session
from tai42_skeleton.operations.sessions.session_acts import stop_input
from tai42_skeleton.operations.sessions.session_map import RecordKeyClaim
from tai42_skeleton.operations.sessions.turn_wait import until_input_ended
from tai42_skeleton.sessions.input_content import InputContentRefusedError

if TYPE_CHECKING:
    from tai42_skeleton.conversations.turn.overlap import Batch

logger = logging.getLogger("tai42_skeleton.conversations.turn")

#: The status of an operation failure that is the platform's own fault, never a refusal the sender is answered.
_INTERNAL: Final = 500


#: The namespace of the ids a route's messages are delivered as: one record, one input.
_MESSAGE_INPUTS: Final = uuid.UUID("5d8f0c1e-6a43-4b8e-9a0b-2f6c7e31d4a9")


def _input_id(record: ConversationRecord) -> str:
    return str(uuid.uuid5(_MESSAGE_INPUTS, record.message_id))


@dataclass(frozen=True, slots=True)
class SessionTaken:
    """A message ``session_id`` took as its input ``input_id``: the session answers the sender."""

    session_id: str
    input_id: str

    @property
    def outcome(self) -> _SilentOutcome:
        """The route turn's outcome: silent, its reply the session's later replies."""
        return _SilentOutcome(
            reply_pending=True, note=f"delivered to session {self.session_id} as input {self.input_id}"
        )


def delivered_input(record: ConversationRecord) -> SessionTaken | None:
    """The session input ``record``'s completed turn delivered its message as, else ``None``."""
    if not record.reply_pending or record.target_kind != "session" or record.target_name is None:
        return None
    return SessionTaken(record.target_name, _input_id(record))


async def until_session_turn_ended(route: ConversationRoute, batch: Batch, taken: SessionTaken) -> None:
    """Return once the session's turn on the delivered input ended, the thread's order held by the caller to then.

    On a ``running: cancel`` route a newer message of the thread meanwhile writes the stop naming the input, once, for
    that message; the wait goes on to the turn's end or the input's drop.
    """
    if route.overlap.running != "cancel" or not is_message_turn(batch.lead):
        await until_input_ended(taken.session_id, taken.input_id)
        return
    ended = asyncio.ensure_future(until_input_ended(taken.session_id, taken.input_id))
    stopping = asyncio.ensure_future(_stop_for_newer_message(batch, taken))
    try:
        await asyncio.wait({ended, stopping}, return_when=asyncio.FIRST_COMPLETED)
        if stopping.done():
            stopping.result()
        await ended
    finally:
        ended.cancel()
        stopping.cancel()


async def _stop_for_newer_message(batch: Batch, taken: SessionTaken) -> None:
    newer = await until_newer_message(batch)
    await stop_input(taken.session_id, taken.input_id, newer)


async def session_took(record: ConversationRecord) -> SessionTaken | None:
    """The session holding the input ``record``'s message was delivered as, else ``None``."""
    input_id = _input_id(record)
    session_id = await input_session(input_id)
    return None if session_id is None else SessionTaken(session_id, input_id)


def _refusal(exc: OperationError | HeldNameGoneError | UnservedAttachmentError) -> _FailedOutcome:
    """The failed turn of a refusal: ``rejected_unsupported_type`` for the input's content, else ``unavailable``."""
    if isinstance(exc, (InputContentRefusedError, MediaRefusedError, UnservedAttachmentError)):
        return _FailedOutcome(
            error=f"input refused: {error_text(exc)}",
            reply=None,
            owed="rejected_unsupported_type",
            failure_kind="input_refused",
        )
    return _FailedOutcome(
        error=f"input refused: {error_text(exc)}", reply=None, owed="unavailable", failure_kind="input_refused"
    )


def _session_input(text: str, attachments: list[MediaItem] | None) -> SessionInput:
    """The input the message carries; an attachment that is no medium the platform serves raises."""
    return SessionInput(text=text or None, attachments=served_attachment_ids(attachments))


def _target(route: ConversationRoute, record: ConversationRecord) -> SessionTarget | AgentTarget:
    """The session the message goes to: the ``session`` target's, or the address's on an ``agent`` target."""
    if route.target_kind == "session":
        return SessionTarget(route.target_name)
    return AgentTarget(
        route.target_name, RecordKeyClaim(kind="route", name=route.route_name, key=thread_address(record.thread_id))
    )


async def _delivered(
    route: ConversationRoute, record: ConversationRecord, body: SessionInput
) -> SessionTaken | _ToolOutcome:
    """Hand ``body`` over to its session; a refusal is the failed turn."""
    request = SessionHandOver(
        target=_target(route, record),
        input_id=_input_id(record),
        body=body,
        reply_to={
            "route": route.route_name,
            "address": record.client_address,
            "message_id": record.message_id,
            "inbound_kind": record.inbound_kind,
        },
    )
    working_signal.stop(record.message_id)
    try:
        handed = await hand_over(request)
    except HeldNameGoneError as exc:
        return _refusal(exc)
    except OperationError as exc:
        if exc.status == _INTERNAL:
            raise
        return _refusal(exc)
    return SessionTaken(handed.session_id, handed.input_id)


async def _run_session_turn(
    route: ConversationRoute, text: str, *, record: ConversationRecord, attachments: list[MediaItem] | None
) -> SessionTaken | _ToolOutcome:
    """Deliver the message as an input of its session, as the route's ``runs_as`` key.

    A structured event is delivered as its JSON text. The session that took it, or the failed turn of a refusal.
    """
    try:
        body = _session_input(_participant_text(record) if record.inbound_kind == "event" else text, attachments)
    except UnservedAttachmentError as exc:
        return _refusal(exc)
    async with AsyncExitStack() as turn_bind:
        bound = await bind_route_turn(turn_bind, route)
        if not isinstance(bound, CallerIdentity):
            return bound
        try:
            return await _delivered(route, record, body)
        except Exception as exc:
            logger.exception("conversations: delivering the message of route %r failed", route.route_name)
            return _FailedOutcome(error=f"turn error: {error_text(exc)}", reply=None)


__all__ = ["SessionTaken", "_run_session_turn", "delivered_input", "session_took", "until_session_turn_ended"]
