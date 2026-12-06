"""The turn of a session-kind route: the message delivered as an input of the session its target names.

An ``agent`` target names an agent template: an address goes to the session the address -> session map gives it,
opened by the principal of the route's key on the address's first message. A ``session`` target names the one
session every address goes to. The input is written through the one input seam under the route's door and key,
its ``reply_to`` the route and the sender's address: the session answers there. A message the turn cannot deliver is
the route's failed turn of the address with its cause, its sender answered from the route's catalogue —
``rejected_unsupported_type`` for its content, ``unavailable`` for every other refusal.
"""

from __future__ import annotations

import logging
from contextlib import AsyncExitStack
from typing import Final

from tai42_contract.conversations import ConversationRoute
from tai42_contract.errors import OperationError
from tai42_contract.interactions import MediaItem, served_media_id
from tai42_contract.sessions import SessionInput, SessionOrigin

from tai42_skeleton.authz.identity import CallerIdentity
from tai42_skeleton.conversations.models import ConversationRecord
from tai42_skeleton.conversations.thread_ids import thread_address
from tai42_skeleton.conversations.turn.outcome import _FailedOutcome, _SilentOutcome, _ToolOutcome
from tai42_skeleton.conversations.turn.tool_turn import _bind_route_turn
from tai42_skeleton.operations.errors import BadRequestError, ConflictError
from tai42_skeleton.operations.sessions.address_sessions import AddressClaim
from tai42_skeleton.operations.sessions.input_seam import deliver_input
from tai42_skeleton.operations.sessions.session_open import address_session_opened

logger = logging.getLogger("tai42_skeleton.conversations.turn")

#: The status of an operation failure that is the platform's own fault, never a refusal the sender is answered.
_INTERNAL: Final = 500


def _unavailable(cause: str) -> _FailedOutcome:
    return _FailedOutcome(error=cause, reply=None, owed="unavailable")


def _refusal(exc: OperationError) -> _FailedOutcome:
    """The failed turn of a refusal: ``rejected_unsupported_type`` for the input's content, else ``unavailable``."""
    if isinstance(exc, BadRequestError):
        return _FailedOutcome(error=f"input refused: {exc}", reply=None, owed="rejected_unsupported_type")
    return _unavailable(f"input refused: {exc}")


def _session_input(text: str, attachments: list[MediaItem] | None) -> SessionInput | None:
    """The input the message carries; ``None`` where an attachment is no medium the platform serves."""
    media_ids = [served_media_id(item.url) for item in attachments or []]
    if any(media_id is None for media_id in media_ids):
        return None
    return SessionInput(text=text or None, attachments=[media_id for media_id in media_ids if media_id is not None])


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
) -> _ToolOutcome | ConflictError:
    """Deliver ``body`` to its session; the ended session's refusal returned, every other refusal its failed turn."""
    try:
        session_id = await _session_of(route, record)
    except OperationError as exc:
        if exc.status == _INTERNAL:
            raise
        return _unavailable(f"session refused: {exc}")
    try:
        answer = await deliver_input(
            session_id, body, reply_to={"route": route.route_name, "address": record.client_address}
        )
    except ConflictError as exc:
        return exc
    except OperationError as exc:
        if exc.status == _INTERNAL:
            raise
        return _refusal(exc)
    return _SilentOutcome(note=f"delivered to session {session_id} as input {answer['input_id']}")


async def _delivered(route: ConversationRoute, record: ConversationRecord, body: SessionInput) -> _ToolOutcome:
    """Deliver ``body``; an ``agent`` target's address whose session ended meanwhile opens a new one, once."""
    delivered = await _delivered_once(route, record, body)
    if isinstance(delivered, ConflictError) and route.target_kind == "agent":
        delivered = await _delivered_once(route, record, body)
    if isinstance(delivered, ConflictError):
        return _unavailable(f"input refused: {delivered}")
    return delivered


async def _run_session_turn(
    route: ConversationRoute, text: str, *, record: ConversationRecord, attachments: list[MediaItem] | None
) -> _ToolOutcome:
    """Deliver the message as an input of its session, as the route's ``runs_as`` key."""
    body = _session_input(text, attachments)
    if body is None:
        return _FailedOutcome(
            error="input refused: an attachment is no medium the platform serves",
            reply=None,
            owed="rejected_unsupported_type",
        )
    async with AsyncExitStack() as turn_bind:
        bound = await _bind_route_turn(turn_bind, route)
        if not isinstance(bound, CallerIdentity):
            return bound
        try:
            return await _delivered(route, record, body)
        except Exception as exc:
            logger.exception("conversations: delivering the message of route %r failed", route.route_name)
            return _FailedOutcome(error=f"turn error: {exc}", reply=None)


__all__ = ["_run_session_turn"]
