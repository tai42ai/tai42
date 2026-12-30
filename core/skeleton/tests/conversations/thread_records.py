"""A thread's records as a read of its unseen meets them: a participant's message, an operator's line and a send.

:func:`seed` creates them in the real record store.
"""

from __future__ import annotations

from typing import Any

from tai42_contract.conversations import channel_door

from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus, TurnTarget
from tai42_skeleton.conversations.send_models import AskSend
from tai42_skeleton.conversations.session_replies import SESSION_REPLY_PRINCIPAL

from .conftest import _store, create_record

THREAD_BASE_EPOCH = 1_700_000_000.0
THREAD = "bridge:line:+15550002222"
ADDRESS = "+15550002222"
IDENTITY = "+15550001111"

# The fields each outcome a participant's message ends in sets on its record.
OUTCOMES: dict[str, dict[str, object]] = {
    "answered": {"answer_status": "answered", "delivery_status": DeliveryStatus.PENDING_DELIVERY},
    "error": {"answer_status": "error", "delivery_status": DeliveryStatus.PENDING_DELIVERY, "error": "internal detail"},
    "silent": {"answer_status": None, "delivery_status": DeliveryStatus.SILENT},
    "pending": {"answer_status": None, "delivery_status": DeliveryStatus.ACCEPTED},
    "merged": {"answer_status": None, "delivery_status": DeliveryStatus.MERGED},
    "superseded": {"answer_status": None, "delivery_status": DeliveryStatus.SUPERSEDED},
}


def client_record(
    message_id: str,
    at: float,
    *,
    status: str,
    target: TurnTarget | None,
    target_action: str | None,
    route_name: str = "line",
    thread_id: str = THREAD,
    **over: object,
) -> ConversationRecord:
    """A participant's message at ``at`` with the outcome ``status`` names, its turn's ``target`` and action."""
    fields: dict[str, object] = {
        "message_id": message_id,
        "route_name": route_name,
        "door": channel_door("twilio"),
        "thread_id": thread_id,
        "client_address": ADDRESS,
        "our_identity": IDENTITY,
        "provider_message_id": f"P-{message_id}",
        "origin": "client",
        "inbound_text": f"text {message_id}",
        "target_action": target_action,
        "created_at": at,
        "updated_at": at,
        **OUTCOMES[status],
    }
    if status in ("answered", "error"):
        fields["answer"] = f"answer {message_id}"
    if target is not None:
        fields["target_kind"], fields["target_name"] = target
    fields.update(over)
    return ConversationRecord(**fields)  # type: ignore[arg-type]


def operator_record(
    message_id: str,
    at: float,
    *,
    operator_send: bool,
    target: TurnTarget | None = None,
    status: str = "answered",
    caller_principal: str = "operator-1",
    **over: object,
) -> ConversationRecord:
    """An ``operator`` line at ``at``: a hand send, or a line of ``target``'s that no participant's turn carried."""
    fields: dict[str, object] = {
        "message_id": message_id,
        "route_name": "line",
        "door": channel_door("twilio"),
        "thread_id": THREAD,
        "client_address": ADDRESS,
        "our_identity": IDENTITY,
        "origin": "operator",
        "operator_send": operator_send,
        "caller_principal": caller_principal,
        "inbound_text": "",
        "answer_status": status,
        "answer": f"line {message_id}",
        "error": "internal detail" if status == "error" else None,
        "delivery_status": DeliveryStatus.PENDING_DELIVERY,
        "created_at": at,
        "updated_at": at,
    }
    if target is not None:
        fields["target_kind"], fields["target_name"] = target
    fields.update(over)
    return ConversationRecord(**fields)  # type: ignore[arg-type]


def started_record(
    message_id: str, at: float, *, session: str, status: str = "silent", **over: Any
) -> ConversationRecord:
    """A participant's message whose turn handed ``session``'s kind its input."""
    return client_record(message_id, at, status=status, target=("session", session), target_action="started", **over)


def session_reply_record(message_id: str, at: float, *, session: str, **over: Any) -> ConversationRecord:
    """A reply ``session`` sent the address: an ``operator`` record under the session-reply principal."""
    return operator_record(
        message_id,
        at,
        operator_send=False,
        target=("session", session),
        caller_principal=SESSION_REPLY_PRINCIPAL,
        **over,
    )


def send_record(
    message_id: str, at: float, *, turn: str | None = None, session: str | None = None
) -> ConversationRecord:
    """A send record made inside the turn ``turn`` names, or outside any turn; ``session``'s ask where it names one."""
    return ConversationRecord(
        message_id=message_id,
        route_name="line",
        door=channel_door("twilio"),
        thread_id=THREAD,
        client_address=ADDRESS,
        our_identity=IDENTITY,
        origin="send",
        sent_by="notify" if session is None else "ask",
        ask=None
        if session is None
        else AskSend(interaction_id=f"i-{message_id}", answer_format="text", sensitive=False),
        turn_message_id=turn,
        inbound_text="",
        answer_status="answered",
        answer=f"sent {message_id}",
        delivery_status=DeliveryStatus.DELIVERED,
        created_at=at,
        updated_at=at,
        target_kind=None if session is None else "session",
        target_name=session,
    )


async def seed(*records: ConversationRecord) -> None:
    """Create ``records``, one at intake holding its intake lease as the door creates it."""
    for record in records:
        lease = "intake-1" if record.delivery_status is DeliveryStatus.ACCEPTED else None
        await create_record(_store(), record, intake_token=lease)
