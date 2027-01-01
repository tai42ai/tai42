"""The inbound descriptor, subject, ambient state context and run attribution a turn surfaces.

Surfaced on the turn's payload and deposited around its target run.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final

from tai42_contract.channels import ReplyWindow
from tai42_contract.conversations import ConversationRoute, Person, ReplyTo, door_channel
from tai42_contract.interactions import ConvertedMedia, LocationElement, MediaItem
from tai42_contract.monitoring import RunAttribution
from tai42_contract.states import PERSON_KIND, StateContext, SubjectCandidates

from tai42_skeleton.conversations.models import ConversationRecord

if TYPE_CHECKING:
    from tai42_skeleton.conversations.turn.unseen import ThreadUnseen

#: What the files a turn hands on were converted to, each outcome by its file's ``url``.
type FileOutcomes = Mapping[str, ConvertedMedia]
NOTHING_CONVERTED: Final[FileOutcomes] = MappingProxyType({})


def _inbound_id_and_source(record: ConversationRecord) -> tuple[str | None, str | None]:
    """The inbound descriptor's ``id`` and ``source`` for this record.

    The ``id`` is the channel provider id / the event id / the api record id; the
    ``source`` is the channel name / ``event:{kind}`` / ``api`` — the door the
    turn entered through, named generically. Shared by the ``turn`` block, its ``unseen``
    entries and the ambient conversation state context so all name the same inbound message.
    """
    if record.inbound_kind == "event":
        # The model invariant guarantees an event record carries its ``inbound_event``.
        event = record.inbound_event or {}
        return event["event_id"], f"event:{event['kind']}"
    channel = door_channel(record.door)
    if channel is not None:
        return record.provider_message_id, channel
    return record.message_id, "api"


def _event_block(record: ConversationRecord) -> dict[str, object]:
    """The ``{id, kind, payload}`` block of an event record's structured inbound."""
    # The model invariant guarantees an event record carries its ``inbound_event``.
    event = record.inbound_event or {}
    return {"id": event["event_id"], "kind": event["kind"], "payload": event["payload"]}


def _participant_text(record: ConversationRecord) -> str:
    """The text a record's inbound reads as in a session's input and its lines: a structured event's as JSON text."""
    if record.inbound_kind == "event":
        return json.dumps(_event_block(record))
    return record.inbound_text


def _file_entry(file: dict[str, Any], converted: FileOutcomes) -> dict[str, Any]:
    """The dumped media item ``file`` with its outcome of ``converted``; as it is where it has none."""
    outcome = converted.get(file["url"])
    return file if outcome is None else file | {"converted": outcome.model_dump(mode="json")}


def _inbound_fields(
    *,
    params: dict[str, str] | None,
    form: dict[str, Any] | None,
    form_tag: str | None,
    attachments: list[MediaItem] | None,
    location: LocationElement | None,
    reply_to: ReplyTo | None,
    converted: FileOutcomes,
) -> dict[str, object]:
    """The structured inbound a message carried beside its text, each key present only when carried.

    Each attachment carries its outcome of ``converted``.
    """
    fields: dict[str, object] = {}
    if params:
        fields["params"] = params
    if form is not None:
        fields["form"] = form
    if form_tag is not None:
        fields["form_tag"] = form_tag
    if attachments is not None:
        fields["attachments"] = [_file_entry(a.model_dump(mode="json"), converted) for a in attachments]
    if location is not None:
        fields["location"] = location.model_dump(mode="json")
    if reply_to is not None:
        fields["reply_to"] = reply_to.model_dump(mode="json")
    return fields


def _record_inbound_fields(record: ConversationRecord, converted: FileOutcomes) -> dict[str, object]:
    """The :func:`_inbound_fields` of ``record``'s message: what the record stores, with ``converted``."""
    return _inbound_fields(
        params=record.inbound_params,
        form=record.inbound_form,
        form_tag=record.inbound_form_tag,
        attachments=record.inbound_attachments,
        location=record.inbound_location,
        reply_to=record.inbound_reply_to,
        converted=converted,
    )


def _turn_block(
    record: ConversationRecord,
    route: ConversationRoute,
    *,
    address: str,
    person: Person | None,
    locales: tuple[str, ...],
    thread_id: str,
    reply_window: ReplyWindow,
    unseen: ThreadUnseen,
    converted: FileOutcomes = NOTHING_CONVERTED,
) -> dict[str, object]:
    """The generic ``turn`` block surfaced on a tool turn's payload.

    Carries the turn id (the record's ``message_id``, no new mint), the inbound
    descriptor (``inbound.id`` / ``inbound.kind`` message/event /
    ``inbound.source``), ``address``, the participant's address the reply goes to, and the
    ``subject`` block a state binding's ``subject_expr`` reads — the target scope plus the
    ``person`` id (null off a non-multichannel target), the resolved ``thread`` id and the
    conversation's language, the first of ``locales`` (null when none is known), as the ambient
    state context carries them. ``reply_window`` is the pair's window as the
    channel reported it (``{state, closes_at}``; ``none`` where the channel or address has no window). ``unseen`` is the
    thread's exchanges the target has not seen (:func:`read_unseen`), surfaced as its block, each file with its
    outcome of ``converted``, and ``lines`` the lines of them the target neither said nor was handed, each
    ``{role, content, attachments}``, its files by media id.
    """
    inbound_id, source = _inbound_id_and_source(record)
    return {
        "id": record.message_id,
        "inbound": {"id": inbound_id, "kind": record.inbound_kind, "source": source},
        "address": address,
        "subject": {
            "target_kind": route.target_kind,
            "target_name": route.target_name,
            "person": person.person_id if person is not None else None,
            "thread": thread_id,
            "locale": locales[0] if locales else None,
        },
        "reply_window": reply_window.model_dump(mode="json"),
        "unseen": unseen.block(converted),
        "lines": unseen.lines_block(),
    }


def _conversation_state_context(
    route: ConversationRoute,
    intake: ConversationRecord,
    person: Person | None,
    *,
    locales: tuple[str, ...],
    actor: str | None,
) -> StateContext:
    """The ambient :class:`StateContext` a conversation turn deposits for downstream state writes.

    Every downstream state write resolves its subject and completes its provenance from this one
    door. Its thread is the conversation thread of the address the route fires for; its candidates
    are the ``person`` id (only a multichannel target resolves a person) under the route's target
    scope, with the conversation's languages ``locales``; ``actor`` is the turn's generic attribution ``user_id``,
    ``turn_id`` the intake's ``message_id`` and ``inbound_id`` the inbound message the turn answers — the same identity
    the run trace is stamped with.
    """
    by_kind: dict[str, str] = {PERSON_KIND: person.person_id} if person is not None else {}
    inbound_id, _source = _inbound_id_and_source(intake)
    return StateContext(
        door=route.door,
        candidates=SubjectCandidates(
            target_kind=route.target_kind,
            target_name=route.target_name,
            by_kind=by_kind,
            locales=locales,
        ),
        thread=intake.thread_id,
        actor=actor,
        turn_id=intake.message_id,
        inbound_id=inbound_id,
    )


def _conversation_attribution(
    route: ConversationRoute, intake: ConversationRecord, person: Person | None
) -> RunAttribution:
    """The generic :class:`RunAttribution` a conversation turn's run trace is stamped with.

    ``user_id`` is person-FIRST — a resolved (linked or provisional) person's stable
    ``person_id`` — falling back to the raw ``{channel}:{client_address}`` the door saw
    when no person exists (the plain, non-multichannel path). ``session_id`` is the
    RESOLVED thread — the route-keyed ``bridge:{route}:{address}`` or the ``@person``
    aggregated thread — so a person's runs across channels group under one session.
    ``tags`` carry the route; ``metadata`` carries the channel + our-identity (present
    only for a channel door). All generic — the platform assigns no meaning.
    """
    metadata: dict[str, Any] = {}
    channel = door_channel(intake.door)
    if channel is not None:
        metadata["channel"] = channel
    if intake.our_identity is not None:
        metadata["our_identity"] = intake.our_identity
    if person is not None:
        user_id = person.person_id
    elif channel is not None:
        user_id = f"{channel}:{intake.client_address}"
    else:
        # API door with no resolved person: the address alone — never a literal
        # "None:" prefix, since this string doubles as the erasure key.
        user_id = intake.client_address
    return RunAttribution(
        user_id=user_id,
        session_id=intake.thread_id,
        tags=[f"route:{route.route_name}"],
        metadata=metadata,
    )
