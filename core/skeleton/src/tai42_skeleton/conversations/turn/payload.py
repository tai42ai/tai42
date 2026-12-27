"""The document a route's turn is shaped from: the message, its sender and route, its ``turn`` block, what rode with it.

A tool target's turn dispatches from it and a session's turn runs its route's start program over it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from tai42_contract.conversations import ConversationRoute, Person, door_channel
from tai42_contract.interactions import LocationElement, MediaItem

from tai42_skeleton.conversations.models import ConversationRecord
from tai42_skeleton.conversations.turn.context import _event_block, _record_inbound_fields, _turn_block
from tai42_skeleton.conversations.turn.overlap import is_message_turn

if TYPE_CHECKING:
    from tai42_contract.channels import ReplyWindow

    from tai42_skeleton.conversations.turn.overlap import Batch
    from tai42_skeleton.conversations.turn.unseen import ThreadUnseen


def _overlap_message_entries(records: list[ConversationRecord]) -> list[dict[str, object]]:
    """The ``{id, text, accepted_at}`` payload entries for a batch's records, media/form when carried.

    Each record contributes its id, verbatim inbound text and acceptance moment, plus its
    ``form`` / ``form_tag`` / ``attachments`` / ``location`` / ``reply_to`` when it carried them — the shape the
    ``messages`` and ``superseded`` payload keys share under ``deliver="all"``.
    """
    entries: list[dict[str, object]] = []
    for r in records:
        entry: dict[str, object] = {"id": r.message_id, "text": r.inbound_text, "accepted_at": r.created_at}
        entries.append(entry | _record_inbound_fields(r))
    return entries


def _structured_inbound(
    record: ConversationRecord,
    *,
    params: dict[str, str] | None,
    form: dict[str, Any] | None,
    form_tag: str | None,
    attachments: list[MediaItem] | None,
    location: LocationElement | None,
) -> dict[str, object]:
    """The optional structured payload keys of a route's turn, each present only when carried.

    ``params`` (when non-empty), ``form``, ``form_tag``, ``attachments`` and ``location`` are the
    turn's own; ``reply_to`` is the quoted message the intake record resolved.
    """
    fields: dict[str, object] = {}
    if params:
        fields["params"] = params
    if form is not None:
        fields["form"] = form
    if form_tag is not None:
        fields["form_tag"] = form_tag
    if attachments is not None:
        fields["attachments"] = [a.model_dump(mode="json") for a in attachments]
    if location is not None:
        fields["location"] = location.model_dump(mode="json")
    if record.inbound_reply_to is not None:
        fields["reply_to"] = record.inbound_reply_to.model_dump(mode="json")
    return fields


def turn_payload(
    route: ConversationRoute,
    text: str,
    client_address: str,
    thread_id: str,
    *,
    record: ConversationRecord,
    batch: Batch,
    person: Person | None,
    locales: tuple[str, ...],
    params: dict[str, str] | None,
    form: dict[str, Any] | None,
    form_tag: str | None,
    attachments: list[MediaItem] | None,
    location: LocationElement | None,
    reply_window: ReplyWindow,
    unseen: ThreadUnseen,
) -> dict[str, object]:
    """The document a route's turn is shaped from: a tool target's dispatch payload, a session's start program's input.

    Carries the message/sender/route/event/person fields, the optional structured fields of
    :func:`_structured_inbound`, plus the generic ``turn`` block, which names
    ``client_address``, where the turn's reply goes, on every turn. ``route`` is the name of the
    conversation route the turn entered through — a required non-blank string on every door, so a tool
    bound to several routes can tell them apart. An event turn nulls
    ``message``/``sender`` and carries its structured ``event``; the person and
    the optional structured fields ride only when present. Under ``deliver="all"``
    (a message turn only) the payload gains ``messages`` — the batch in order — and,
    when non-empty, ``superseded``; ``message`` and ``attachments`` are then the turn's whole
    text and files, in order, and the lead's own top-level ``form``/``location`` stay the lead's.
    """
    payload: dict[str, object] = {
        "message": text,
        "sender": client_address,
        "our_identity": route.our_identity,
        "channel": door_channel(route.door),
        "route": route.route_name,
        "thread_id": thread_id,
        "turn": _turn_block(
            record,
            route,
            address=client_address,
            person=person,
            locales=locales,
            thread_id=thread_id,
            reply_window=reply_window,
            unseen=unseen,
        ),
    }
    if record.inbound_kind == "event":
        # An event turn has no human text and no sender; its structured payload rides the
        # dedicated ``event`` key, and ``message``/``sender`` are null so a start_expr
        # (and the default kwargs) never read an event as a text message.
        payload["message"] = None
        payload["sender"] = None
        payload["event"] = _event_block(record)
    if person is not None:
        payload["person_id"] = person.person_id
        payload["person_addresses"] = [a.model_dump(mode="json") for a in person.addresses]
    payload |= _structured_inbound(
        record, params=params, form=form, form_tag=form_tag, attachments=attachments, location=location
    )
    if route.overlap.deliver == "all" and is_message_turn(record):
        # The whole turn: the ordered batch, and the superseded records it carries when non-empty.
        # An event turn is never batched, so it never grows these keys.
        payload["messages"] = _overlap_message_entries(batch.members)
        if batch.superseded:
            payload["superseded"] = _overlap_message_entries(batch.superseded)
    return payload


__all__ = ["turn_payload"]
