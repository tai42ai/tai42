"""The platform event a delivery outcome fires: a recorded outgoing message landed in a status a consumer can act on."""

from __future__ import annotations

from typing import Any, Final

from tai42_contract.conversations import door_channel

from tai42_skeleton.conversations.models import TERMINAL_STATUSES, ConversationRecord, DeliveryStatus
from tai42_skeleton.conversations.thread_ids import person_id_of
from tai42_skeleton.hooks.platform_events import emit_platform_event

__all__ = [
    "ANNOUNCED_STATUSES",
    "DELIVERY_STATUS_CHANGED_EVENT_TOPIC",
    "announce_delivery_status",
    "delivery_status_payload",
    "turn_id_of",
    "unreadable_payload",
]

#: Fired by the record store when a write lands a recorded outgoing message in a delivery outcome:
#: ``provisional`` (the medium accepted the message) or any terminal status (``delivered``, ``failed``,
#: ``outcome_unknown``, ``silent``, ``shed``, ``merged``, ``superseded``). Never on the hops a record
#: makes on the way (``accepted``, ``pending_delivery``, ``sending``). One event per landing write, so
#: a record that is accepted and later confirmed fires twice, with ``status`` saying which.
DELIVERY_STATUS_CHANGED_EVENT_TOPIC: Final = "conversations_delivery_status_changed"

#: The statuses whose landing fires the event: the medium's acceptance and every terminal state.
ANNOUNCED_STATUSES: Final = TERMINAL_STATUSES | {DeliveryStatus.PROVISIONAL}

#: The ``error`` an unreadable row's event carries.
UNREADABLE_ERROR: Final = "the stored record is unreadable"


def turn_id_of(record: ConversationRecord) -> str | None:
    """The id of the turn whose reply ``record`` is, as the target that ran the turn knows it.

    A client record's own ``message_id``; on every other record its ``turn_message_id`` — a park
    completion's originating turn, a send made inside a turn to that turn's own participant — and
    ``None`` on an operator hand-send, a send outside a turn and a completion bound to no turn.
    """
    return record.message_id if record.origin == "client" else record.turn_message_id


def delivery_status_payload(record: ConversationRecord) -> dict[str, Any]:
    """The event payload for ``record`` as stored after the landing write.

    ``turn_message_id`` is the id of the turn whose reply this message is (:func:`turn_id_of`). ``person_id`` is the
    linked person a person thread names, else ``None``. ``provider_message_ids`` flattens
    ``record.sends``.
    """
    return {
        "message_id": record.message_id,
        "thread_id": record.thread_id,
        "person_id": person_id_of(record.thread_id),
        "route_name": record.route_name,
        "door": record.door,
        "channel": door_channel(record.door),
        "our_identity": record.our_identity,
        "client_address": record.client_address,
        "origin": record.origin,
        "sent_by": record.sent_by,
        "turn_message_id": turn_id_of(record),
        "inbound_kind": record.inbound_kind,
        "status": record.delivery_status.value,
        "provider_message_ids": [pid for sent in record.sends for pid in sent.provider_message_ids],
        "error": record.error,
    }


def unreadable_payload(message_id: str, status: str) -> dict[str, Any]:
    """The payload for a row whose stored record does not decode: its id and landed status, every other key ``None``.

    ``error`` names the row as unreadable.
    """
    return {
        "message_id": message_id,
        "thread_id": None,
        "person_id": None,
        "route_name": None,
        "door": None,
        "channel": None,
        "our_identity": None,
        "client_address": None,
        "origin": None,
        "sent_by": None,
        "turn_message_id": None,
        "inbound_kind": None,
        "status": status,
        "provider_message_ids": None,
        "error": UNREADABLE_ERROR,
    }


async def announce_delivery_status(payload: dict[str, Any]) -> None:
    """Fire the event with ``payload``, best-effort: a hooks-manager fault is logged at WARNING, never raised."""
    await emit_platform_event(
        DELIVERY_STATUS_CHANGED_EVENT_TOPIC,
        payload,
        failure_desc=f"for record {payload['message_id']} landing {payload['status']!r}",
    )
