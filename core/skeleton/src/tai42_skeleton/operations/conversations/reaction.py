"""The message-reaction door: put an emoji on the participant's message a record of the route holds."""

from __future__ import annotations

from typing import Any

from tai42_contract.channels import MessageReaction
from tai42_contract.conversations import door_channel
from tai42_contract.errors import UnavailableError

from tai42_skeleton.channels.capabilities import message_reactor
from tai42_skeleton.channels.registry import resolve_channel
from tai42_skeleton.conversations.sends import require_sender
from tai42_skeleton.operations.decorator import operation
from tai42_skeleton.operations.errors import (
    BadRequestError,
    NotFoundError,
    NotSupportedError,
    UpstreamError,
    translate_channel_refusal,
)
from tai42_skeleton.operations.response_models.conversations import MessageReactionAck

from .backend import _record_not_found, _require_backend, _require_route, _route_record
from .models import MessageReactionSend
from .routes import _validate_route_name


@operation(
    summary="Put an emoji on a participant's message",
    tool_name="send_conversation_reaction",
    tags=["conversations"],
    destructive=True,
    errors=[BadRequestError, NotFoundError, NotSupportedError, UnavailableError, UpstreamError],
    request_model=MessageReactionSend,
    response_model=MessageReactionAck,
)
async def react_to_message(route_name: str, message_id: str, emoji: str) -> dict[str, Any]:
    """Put ``emoji`` on the participant's message the record ``message_id`` of ``route_name`` holds.

    In a turn, the two are the payload's ``route`` and ``turn.id``. ``emoji`` is in the channel's own form: a
    character, or a name where the channel names its emoji. The reaction goes out as the route's account, on the
    connection the route names, and nothing of it is recorded.

    Returns ``{"reacted": true}`` once the channel took it. An unknown route, and a record that is missing or on
    another route, is a 404. A blank ``emoji``, a record with no medium message (an API-door message, an event, a
    message the platform sent), a channel no longer registered and an emoji the channel refuses are each a 400. A
    channel without message reactions is a 501. A transient delivery failure is a 503, carrying the medium's
    ``retry_after`` when it named one. A permanent one is a 502, as is a connection the route's owner may not use
    and a route that answers on another channel or as another account now, where the channel is not called.
    """
    _validate_route_name(route_name)
    if not emoji.strip():
        raise BadRequestError("emoji must be a non-blank string")
    manager = _require_backend()
    route = await _require_route(manager, route_name)
    record = await _route_record(manager, route_name, message_id)
    if record is None:
        raise _record_not_found(message_id)
    channel = door_channel(record.door)
    if channel is None or record.our_identity is None or record.inbound_message_id is None:
        raise BadRequestError(f"message {message_id!r} has no medium message to react to")
    try:
        channel_obj = resolve_channel(channel)
    except ValueError as exc:
        raise BadRequestError(str(exc)) from exc
    with translate_channel_refusal():
        react = message_reactor(channel_obj, channel)
        await require_sender(route, channel, record.our_identity)
        await react(
            MessageReaction(
                recipient=record.client_address,
                sender_identity=record.our_identity,
                medium_message_id=record.inbound_message_id,
                emoji=emoji,
            )
        )
    return {"reacted": True}
