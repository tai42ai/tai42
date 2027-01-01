"""The platform event of an inbound on a thread in manual mode, where a person answers by hand.

A message's or an event's is emitted when the inbound is accepted, before its turn; an answer's after the reply is
written on the question's record, because it carries the reply as stored; a refused reply's when it is refused. Every
emit is a root task of its own, so no turn, thread or run waits on it or fails with it.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Coroutine
from datetime import UTC, datetime
from typing import Any

from tai42_contract.channels import AnswerClaim
from tai42_contract.conversations import ConversationRoute, ReplyTo, door_channel
from tai42_contract.conversations.routes import ROUTE_KIND

from tai42_skeleton.app.root_task import spawn_held_root_task
from tai42_skeleton.conversations import cache
from tai42_skeleton.conversations.mode import effective_mode
from tai42_skeleton.conversations.models import ConversationRecord
from tai42_skeleton.conversations.pair_code_mask import masked_value
from tai42_skeleton.conversations.reply_to import resolve_ask_reply_to
from tai42_skeleton.conversations.settings import conversations_settings
from tai42_skeleton.conversations.thread_ids import person_id_of
from tai42_skeleton.conversations.turn.context import (
    NOTHING_CONVERTED,
    _event_block,
    _inbound_fields,
    _record_inbound_fields,
)
from tai42_skeleton.conversations.turn.routing import _masks_reply, resolve_thread_id
from tai42_skeleton.hooks.platform_events import emit_platform_event
from tai42_skeleton.hooks.runs.models import OwnedRecordName

logger = logging.getLogger(__name__)

__all__ = [
    "MANUAL_INBOUND_EVENT_TOPIC",
    "announce_manual_answer",
    "announce_manual_inbound",
    "announce_refused_reply",
    "manual_answer_payload",
    "manual_inbound_payload",
    "refused_reply_payload",
]

MANUAL_INBOUND_EVENT_TOPIC = "conversations_inbound_manual"

# The announcements in flight.
_ANNOUNCEMENTS: set[asyncio.Task[None]] = set()


def _announce(emit: Coroutine[Any, Any, None], *, of: str) -> None:
    """Run ``emit``, the emit of the inbound ``of``, as a root task; what it raises is logged at ERROR."""
    spawn_held_root_task(
        emit,
        held=_ANNOUNCEMENTS,
        logger=logger,
        failure="conversations: the manual-mode event of %s was not fired",
        failure_args=(of,),
    )


async def _emit(route: ConversationRoute, payload: Callable[[], dict[str, Any]], *, failure_desc: str) -> None:
    """Emit ``payload()`` on the topic, about ``route``: it reaches the hooks of the route's readers alone."""
    await emit_platform_event(
        MANUAL_INBOUND_EVENT_TOPIC,
        payload(),
        failure_desc=f"{failure_desc} on route {route.route_name!r}",
        about=OwnedRecordName(kind=ROUTE_KIND.key, name=route.route_name),
    )


def _place_fields(route: ConversationRoute, record: ConversationRecord, *, thread_id: str) -> dict[str, Any]:
    """Where ``record`` sits, its conversation on ``thread_id``, and the target of ``route`` that did not answer it."""
    return {
        "message_id": record.message_id,
        "thread_id": thread_id,
        "person_id": person_id_of(thread_id),
        "route_name": route.route_name,
        "door": record.door,
        "channel": door_channel(record.door),
        "our_identity": record.our_identity,
        "client_address": record.client_address,
        "target_kind": route.target_kind,
        "target_name": route.target_name,
    }


def manual_inbound_payload(route: ConversationRoute, record: ConversationRecord) -> dict[str, Any]:
    """The event's payload for the message or the event ``record`` stores.

    An event carries its structured ``event`` and a null ``message``. The structured fields are present only when
    carried.
    """
    payload = _place_fields(route, record, thread_id=record.thread_id) | {
        "inbound_kind": record.inbound_kind,
        "accepted_at": record.created_at,
    }
    if record.inbound_kind == "event":
        payload |= {"message": None, "event": _event_block(record)}
    else:
        payload["message"] = record.inbound_text
    return payload | _record_inbound_fields(record, NOTHING_CONVERTED)


def announce_manual_inbound(route: ConversationRoute, record: ConversationRecord) -> None:
    """Announce the message or the event ``record`` stores."""
    _announce(
        _emit(
            route, lambda: manual_inbound_payload(route, record), failure_desc=f"for the inbound {record.message_id}"
        ),
        of=record.message_id,
    )


def _reply_payload(
    route: ConversationRoute,
    record: ConversationRecord,
    *,
    thread_id: str,
    params: dict[str, str] | None,
    reply_to: ReplyTo | None,
) -> dict[str, Any]:
    """What the payload of any reply to the question of ``record``, its send record, holds.

    ``thread_id`` is the thread the conversation goes by at the reply. ``params`` and ``reply_to`` are present only
    when the reply carried them, ``params`` never on a sensitive question: a channel's enrichment can hold what was
    answered.
    """
    if record.ask is None:
        raise ValueError(f"send record {record.message_id} carries no question")
    question = {
        "interaction_id": record.ask.interaction_id,
        "question": record.answer,
        "answer_format": record.ask.answer_format,
        "sensitive": record.ask.sensitive,
    }
    beside = _inbound_fields(
        params=None if record.ask.sensitive else params,
        form=None,
        form_tag=None,
        attachments=None,
        location=None,
        reply_to=reply_to,
        converted=NOTHING_CONVERTED,
    )
    return _place_fields(route, record, thread_id=thread_id) | question | beside


def manual_answer_payload(
    route: ConversationRoute, record: ConversationRecord, *, thread_id: str, params: dict[str, str] | None
) -> dict[str, Any]:
    """The event's payload for the reply ``record``, a question's send record, carries.

    ``answer`` is the reply as stored: null on a sensitive question, a masked pairing code masked.
    """
    if record.ask_reply is None:
        raise ValueError(f"send record {record.message_id} carries no answer")
    reply = record.ask_reply.model_dump(mode="json")
    return _reply_payload(route, record, thread_id=thread_id, params=params, reply_to=record.ask_reply.reply_to) | {
        "inbound_kind": "answer",
        "answer": reply["answer"],
        "answered_at": reply["answered_at"],
    }


def refused_reply_payload(
    route: ConversationRoute,
    record: ConversationRecord,
    *,
    thread_id: str,
    said: dict[str, Any],
    params: dict[str, str] | None,
    medium_message_id: str | None,
    reply_to: ReplyTo | None,
) -> dict[str, Any]:
    """The event's payload for a reply the question of ``record``, its send record, refused; the question stands.

    ``said`` is the ``reply`` and its refusal's ``reason``, ``field`` and ``errors``. Each is null on a sensitive
    question: a refusal can quote the reply.
    """
    payload = _reply_payload(route, record, thread_id=thread_id, params=params, reply_to=reply_to)
    return (
        payload
        | {
            "inbound_kind": "refused_reply",
            "refused_at": datetime.now(UTC).isoformat(),
            "medium_message_id": medium_message_id,
        }
        | (dict.fromkeys(said) if payload["sensitive"] else said)
    )


async def _manual_place(record: ConversationRecord) -> tuple[ConversationRoute, str] | None:
    """The route and the thread of the question ``record`` sent, where that conversation is in manual mode; else None.

    The thread is the one its address goes by now, which a link or an unlink since the question moved. A route that
    is gone raises.
    """
    route = await cache.get_conversations_manager().get_route(record.route_name)
    if route is None:
        raise LookupError(f"route {record.route_name!r} of the question {record.message_id} no longer exists")
    thread_id = await resolve_thread_id(route, record.client_address)
    return (route, thread_id) if await effective_mode(route, thread_id) == "manual" else None


async def announce_manual_answer(record: ConversationRecord, *, params: dict[str, str] | None) -> None:
    """Announce the reply ``record`` carries where its conversation is in manual mode; nothing otherwise.

    ``record`` is the question's send record as the reply's write left it.
    """
    place = await _manual_place(record)
    if place is None:
        return
    route, thread_id = place
    _announce(
        _emit(
            route,
            lambda: manual_answer_payload(route, record, thread_id=thread_id, params=params),
            failure_desc=f"for the answer on send record {record.message_id}",
        ),
        of=record.message_id,
    )


async def _emit_refused_reply(
    interaction_id: str,
    reply: Any,
    refusal: AnswerClaim,
    *,
    params: dict[str, str] | None,
    medium_message_id: str | None,
    reply_to_medium_message_id: str | None,
) -> None:
    """Emit the refused ``reply`` where a send record carried its question and that conversation is in manual mode."""
    if conversations_settings().in_memory:
        return
    _, record = await cache.get_conversations_manager().records.ask_send_record(interaction_id)
    if record is None:
        return
    place = await _manual_place(record)
    if place is None:
        return
    route, thread_id = place
    # A reason and a form's errors can quote the reply, so they are masked with it.
    said = {"reply": reply, "reason": refusal.reason, "errors": refusal.errors}
    if await _masks_reply(record):
        said = masked_value(said)
    reply_to = await resolve_ask_reply_to(interaction_id, reply_to_medium_message_id)
    await _emit(
        route,
        lambda: refused_reply_payload(
            route,
            record,
            thread_id=thread_id,
            said=said | {"field": refusal.field},
            params=params,
            medium_message_id=medium_message_id,
            reply_to=reply_to,
        ),
        failure_desc=f"for the refused reply to {interaction_id}",
    )


def announce_refused_reply(
    interaction_id: str,
    reply: Any,
    refusal: AnswerClaim,
    *,
    params: dict[str, str] | None,
    medium_message_id: str | None,
    reply_to_medium_message_id: str | None,
) -> None:
    """Announce ``reply``, as the person gave it, which the question ``interaction_id`` refused with ``refusal``.

    Nothing of a refused reply is stored, so its reads run with the emit and its door waits on none of them.
    """
    _announce(
        _emit_refused_reply(
            interaction_id,
            reply,
            refusal,
            params=params,
            medium_message_id=medium_message_id,
            reply_to_medium_message_id=reply_to_medium_message_id,
        ),
        of=interaction_id,
    )
