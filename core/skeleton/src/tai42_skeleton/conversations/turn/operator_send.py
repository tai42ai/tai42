"""The operator-send door: an operator's message into a thread, minted already answered."""

from __future__ import annotations

from typing import Any
from uuid import uuid4

from tai42_contract.channels import ChannelTemplate, Option, OptionSection
from tai42_contract.conversations import AnswerPart, ConversationRoute
from tai42_contract.interactions import LocationElement, MediaItem

from tai42_skeleton.conversations import cache
from tai42_skeleton.conversations.caps import get_turn_caps
from tai42_skeleton.conversations.delivery import spawn_delivery
from tai42_skeleton.conversations.models import DeliveryStatus
from tai42_skeleton.conversations.pair_code_mask import masked_text
from tai42_skeleton.conversations.turn.message_media import claimed_message_media, named_media_ids, parts_media
from tai42_skeleton.conversations.turn.record import _answer_fields, _new_record
from tai42_skeleton.conversations.turn.routing import _multichannel_context


async def operator_send(
    *,
    route: ConversationRoute,
    thread_id: str,
    client_address: str,
    text: str,
    operator_principal: str,
    media: list[MediaItem] | None = None,
    template: ChannelTemplate | None = None,
    options: list[Option] | None = None,
    location: LocationElement | None = None,
    sections: list[OptionSection] | None = None,
    header: MediaItem | None = None,
    footer: str | None = None,
    schema: dict[str, Any] | None = None,
    time_zone: str | None = None,
) -> str:
    """Send an operator's message ``text`` into ``thread_id`` on ``route``, returning its ``message_id``.

    The returned ``message_id`` is a uuid4. No turn runs: the record is minted already
    ``answered`` carrying the operator's text and handed to the delivery machine, which sends
    it from the route identity exactly as it sends a produced answer (same chunking, ledger
    and receipts). Allowed in either mode; it never flips the mode.

    ``media``, ``template``, ``options``, ``location``, ``sections``, ``header``, ``footer``
    and ``schema`` (an ask-less form's answer schema —
    the participant's submission enters the conversation as an ordinary inbound message) are
    OPTIONAL richer-send forms (``time_zone`` rides a ``schema``: the zone of the people the form is
    sent to) — FULL parity with the turn answer path's :class:`AnswerPart`
    vocabulary: when any is set
    the reply is stored as a single rich :class:`AnswerPart` (``message=text`` carrying the
    rich fields), so the delivery machine sends the operator's message with
    its
    rich fields exactly as it sends a produced rich part — including the capability gate: a
    channel that does not advertise the matching ``supports_*_notifications`` flag never
    receives the part, and the record fails loudly instead of the field silently dropping.
    With none set the record stays a plain single-message answer (byte-parity with the
    pre-rich operator send), but for a text carrying a pairing code on a target with multichannel on:
    it is stored masked, as a part under the part's own message cap. A contract-invalid value (an
    empty list/dict, an over-cap value, or a combination the shared composition matrix refuses —
    options XOR sections, schema excludes both, header/footer require a choice surface, template
    standalone) raises before any state is written.

    A ``media`` or ``header`` naming a media of this platform by its served reference is claimed for the record,
    settled before the delivery starts, so the channel that fetches it is served it: a pending upload of
    ``operator_principal`` becomes the record's. An id that is unknown, expired or another's pending upload refuses the
    send (400) with nothing written or sent. Any other url, and an image an ask stored, is sent as it is.

    The send is a transcript write and nothing else: a tool target reads the operator's line at its
    next turn, in that turn's ``turn.unseen``.

    The create → spawn runs under the thread's per-thread FIFO (:meth:`TurnCaps.run_reserved`),
    the same lock in-flight turns take, so the operator's record never lands inside a running turn;
    the HTTP call waits behind an in-flight turn. ``run_reserved`` holds the cross-worker
    thread lease for its span, so an operator send and an in-flight turn on the same thread
    serialize across workers too. As a live-caller sync door the acquisition is bounded by
    ``sync_door_wait_seconds``: a wait past it — behind a turn possibly HITL-paused on another
    worker — raises the loud, retriable :class:`ThreadBusyError` (503) rather than blocking the
    caller past the proxy timeout. A full FIFO raises the loud, retriable
    :class:`ThreadQueueOverflowError` (503) before anything is written.
    """
    # A rich operator send (media/template/options/schema present) stores one
    # :class:`AnswerPart`
    # carrying the text plus its rich fields — the shape the delivery machine sends as a rich
    # part. A plain send keeps ``answer=text`` with no parts (and unbounded by the part
    # message cap, which only governs a part's text), unless it carries a pairing code to mask,
    # which only a part keeps for its delivery.
    multichannel = (
        await _multichannel_context(route, address=client_address, accountable=operator_principal) is not None
    )
    if (
        media is None
        and template is None
        and options is None
        and location is None
        and sections is None
        and header is None
        and footer is None
        and schema is None
        and time_zone is None
        and not (multichannel and masked_text(text) != text)
    ):
        answer: str = text
        answer_parts: list[AnswerPart] | None = None
    else:
        answer, answer_parts = _answer_fields(
            [
                AnswerPart(
                    message=text,
                    media=media,
                    template=template,
                    options=options,
                    location=location,
                    sections=sections,
                    header=header,
                    footer=footer,
                    schema=schema,
                    time_zone=time_zone,
                )
            ],
            multichannel=multichannel,
        )
    message_id = str(uuid4())
    caps = get_turn_caps()
    caps.reserve_thread_slot(thread_id)
    async with caps.run_reserved(thread_id, acquire_timeout_seconds=caps.settings.sync_door_wait_seconds):
        record = _new_record(
            route=route,
            message_id=message_id,
            thread_id=thread_id,
            client_address=client_address,
            caller_principal=operator_principal,
            provider_message_id=None,
            inbound_text="",
            delivery_status=DeliveryStatus.PENDING_DELIVERY,
            answer_status="answered",
            answer=answer,
            answer_parts=answer_parts,
            origin="operator",
            operator_send=True,
            multichannel=multichannel,
        )
        media_ids = named_media_ids(parts_media(answer_parts))
        async with claimed_message_media(media_ids, message_id=message_id, principal=operator_principal):
            await cache.get_conversations_manager().records.create_record(record, route=route, refresh_mode=True)
        spawn_delivery(message_id)
    return message_id
