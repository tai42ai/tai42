"""The turn of a session-kind route: the message delivered as an input of the session its target names.

An ``agent`` target names an agent template: an address goes to the session the address -> session map gives it,
opened by the principal of the route's key on the address's first message. A ``session`` target names the one
session every address goes to. The input is written through the one input seam under the route's door and key,
its ``reply_to`` the route and the sender's address: the session answers there. A message the turn cannot deliver is
the route's failed turn of the address with its cause, its sender answered from the route's catalogue —
``rejected_unsupported_type`` for its content, ``unavailable`` for every other refusal. A message is delivered as the
input its record's id names, so once a session holds that input the turn is the session's, whatever fails after:
the record names the session, and its reply is the session's later replies, each naming the record.
"""

from __future__ import annotations

import logging
import uuid
from contextlib import AsyncExitStack
from dataclasses import dataclass
from typing import Final

from tai42_contract.conversations import ConversationRoute
from tai42_contract.errors import OperationError
from tai42_contract.interactions import MediaItem
from tai42_contract.sessions import SessionInput, SessionOrigin

from tai42_skeleton.authz.identity import CallerIdentity
from tai42_skeleton.conversations.models import ConversationRecord
from tai42_skeleton.conversations.thread_ids import thread_address
from tai42_skeleton.conversations.turn.attachment_media import UnservedAttachmentError, served_attachment_ids
from tai42_skeleton.conversations.turn.outcome import _FailedOutcome, _SilentOutcome, _ToolOutcome
from tai42_skeleton.conversations.turn.route_identity import bind_route_turn
from tai42_skeleton.operations.errors import BadRequestError, ConflictError
from tai42_skeleton.operations.sessions.address_sessions import AddressClaim
from tai42_skeleton.operations.sessions.input_seam import deliver_input, input_session
from tai42_skeleton.operations.sessions.session_open import address_session_opened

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


async def session_took(record: ConversationRecord) -> SessionTaken | None:
    """The session holding the input ``record``'s message was delivered as, else ``None``."""
    input_id = _input_id(record)
    session_id = await input_session(input_id)
    return None if session_id is None else SessionTaken(session_id, input_id)


def _unavailable(cause: str) -> _FailedOutcome:
    return _FailedOutcome(error=cause, reply=None, owed="unavailable")


def _refusal(exc: OperationError) -> _FailedOutcome:
    """The failed turn of a refusal: ``rejected_unsupported_type`` for the input's content, else ``unavailable``."""
    if isinstance(exc, BadRequestError):
        return _FailedOutcome(error=f"input refused: {exc}", reply=None, owed="rejected_unsupported_type")
    return _unavailable(f"input refused: {exc}")


def _session_input(text: str, attachments: list[MediaItem] | None) -> SessionInput | None:
    """The input the message carries; ``None`` where an attachment is no medium the platform serves."""
    try:
        media_ids = served_attachment_ids(attachments)
    except UnservedAttachmentError:
        return None
    return SessionInput(text=text or None, attachments=media_ids)


async def _session_of(route: ConversationRoute, record: ConversationRecord) -> str:
    """The session the message goes to: the ``session`` target's, or the address's on an ``agent`` target."""
    if route.target_kind == "session":
        return route.target_name
    claim = AddressClaim(
        route=route.route_name,
        address=thread_address(record.thread_id),
        origin=SessionOrigin(route=route.route_name, address=record.client_address),
    )
    return await address_session_opened(route.target_name, claim)


async def _delivered_once(
    route: ConversationRoute, record: ConversationRecord, body: SessionInput
) -> SessionTaken | _ToolOutcome | ConflictError:
    """Deliver ``body`` to its session; the ended session's refusal returned, every other refusal its failed turn."""
    try:
        session_id = await _session_of(route, record)
    except OperationError as exc:
        if exc.status == _INTERNAL:
            raise
        return _unavailable(f"session refused: {exc}")
    try:
        answer = await deliver_input(
            session_id,
            body,
            reply_to={"route": route.route_name, "address": record.client_address, "message_id": record.message_id},
            input_id=_input_id(record),
        )
    except ConflictError as exc:
        return exc
    except OperationError as exc:
        if exc.status == _INTERNAL:
            raise
        return _refusal(exc)
    return SessionTaken(session_id, answer["input_id"])


async def _delivered(
    route: ConversationRoute, record: ConversationRecord, body: SessionInput
) -> SessionTaken | _ToolOutcome:
    """Deliver ``body``; an ``agent`` target's address whose session ended meanwhile opens a new one, once."""
    delivered = await _delivered_once(route, record, body)
    if isinstance(delivered, ConflictError) and route.target_kind == "agent":
        delivered = await _delivered_once(route, record, body)
    if isinstance(delivered, ConflictError):
        return _unavailable(f"input refused: {delivered}")
    return delivered


async def _run_session_turn(
    route: ConversationRoute, text: str, *, record: ConversationRecord, attachments: list[MediaItem] | None
) -> SessionTaken | _ToolOutcome:
    """Deliver the message as an input of its session, as the route's ``runs_as`` key.

    The session that took it, or the failed turn of a refusal.
    """
    body = _session_input(text, attachments)
    if body is None:
        return _FailedOutcome(
            error="input refused: an attachment is no medium the platform serves",
            reply=None,
            owed="rejected_unsupported_type",
        )
    async with AsyncExitStack() as turn_bind:
        bound = await bind_route_turn(turn_bind, route)
        if not isinstance(bound, CallerIdentity):
            return bound
        try:
            return await _delivered(route, record, body)
        except Exception as exc:
            logger.exception("conversations: delivering the message of route %r failed", route.route_name)
            return _FailedOutcome(error=f"turn error: {exc}", reply=None)


__all__ = ["SessionTaken", "_run_session_turn", "session_took"]
