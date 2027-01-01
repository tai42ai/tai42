"""The channel door ``accept`` and its admission / rate-cap shed path."""

from __future__ import annotations

import asyncio
import logging
from typing import Any
from uuid import uuid4

from tai42_contract.conversations import BlankInboundTextError, ConversationRoute, Person, ReplyTo
from tai42_contract.interactions import LocationElement, MediaItem
from tai42_contract.locale import normalize_optional_locale

from tai42_skeleton.conversations import cache
from tai42_skeleton.conversations.address import canonical_address
from tai42_skeleton.conversations.caps import AddressAdmission, get_turn_caps
from tai42_skeleton.conversations.delivery import spawn_delivery
from tai42_skeleton.conversations.language import conversation_locales
from tai42_skeleton.conversations.mode import effective_mode
from tai42_skeleton.conversations.models import DeliveryStatus
from tai42_skeleton.conversations.records import ConversationRecordStore
from tai42_skeleton.conversations.reply_texts import resolved_reply_texts
from tai42_skeleton.conversations.reply_to import resolve_reply_to
from tai42_skeleton.conversations.turn.admission import refuse_turn_while_reloading
from tai42_skeleton.conversations.turn.inbound_checks import (
    _checked_attachments,
    _checked_form,
    _checked_form_tag,
    _checked_location,
    _checked_params,
)
from tai42_skeleton.conversations.turn.keys import _channel_bucket_key
from tai42_skeleton.conversations.turn.outcome import _ResolvedOutcome, _text_part
from tai42_skeleton.conversations.turn.record import _new_record, _outcome_record
from tai42_skeleton.conversations.turn.redrive import _resolve_stranded_intake
from tai42_skeleton.conversations.turn.routing import (
    _Multichannel,
    _multichannel_context,
    _resolve_channel_route,
    _resolve_thread,
)
from tai42_skeleton.conversations.turn.schedule import _schedule_turn, _spawn_intake_resolution

logger = logging.getLogger("tai42_skeleton.conversations.turn")


async def accept(
    channel: str,
    our_identity: str,
    client_address: str,
    cap_key: str,
    text: str,
    provider_message_id: str,
    medium_message_id: str | None,
    reply_to_medium_message_id: str | None,
    params: dict[str, str] | None = None,
    form: dict[str, Any] | None = None,
    attachments: list[MediaItem] | None = None,
    location: LocationElement | None = None,
    locale: str | None = None,
    form_tag: str | None = None,
) -> str:
    """Accept one inbound channel message, persist-and-deliver its answer, and return its ``message_id``.

    The ``message_id`` is a uuid4. See :meth:`AppConversations.accept`.

    While a config reload holds the reload gate it refuses first with
    :class:`~tai42_contract.errors.ServerReloadingError` (retriable), before any lookup or write.

    Idempotent on ``(channel, provider_message_id)``: a redelivery returns the existing
    ``message_id`` and starts no second turn. ``medium_message_id`` is stored as the record's
    ``inbound_message_id`` with its message ref, so a later quote of the message finds it; it is
    not the dedupe key. ``reply_to_medium_message_id`` is the medium's id of the message this one
    quotes (``None`` when it quotes none): it is resolved against this thread's records into the
    record's ``inbound_reply_to`` (shed records included) and a tool target's payload ``reply_to``.
    A redelivery resolves nothing, and a store error while resolving propagates with nothing
    written. Every gate that can refuse runs before any
    state is written, so a refusal leaves the pair unclaimed. The turn runs in the
    background; the caller gets the id immediately.

    ``client_address`` is the conversation identity (thread and transcript); ``cap_key``
    is the accountable party the per-address turn cap buckets on, which the door composes.
    Both are canonicalized and a blank ``cap_key`` is refused, so a door that omits the
    accountable key fails loudly rather than silently sharing one bucket.

    Non-empty ``params`` are kept on the record and reach the turn's payload under ``params``; ``None``/empty
    leave the turn without a ``params`` block. The door validates their bounds before accept;
    this seam runs only a cheap isinstance sweep against its in-process caller.

    ``form`` is a structured participant submission (an ask-less form's answers) riding WITH the
    required rendered ``text`` — the text stays the turn every consumer sees, while a tool
    route's ``start_expr`` may map the structured copy from the payload's ``form`` key.
    It is validated here against the contract's transport bounds
    (``validate_inbound_form`` — a JSON object, bounded depth and size, contents opaque and
    untrusted) BEFORE any state is written, and stored on the record's ``inbound_form``
    beside the text (shed records included).

    ``form_tag`` is the caller-set opaque per-send tag the platform handed out with the form
    this submission answers, carried back beside ``form``. It is bounded and REQUIRES ``form``
    (``_checked_form_tag``) BEFORE any state is written, stored on the record's
    ``inbound_form_tag`` (shed records included), and surfaced to a tool target's payload under
    the stable ``form_tag`` key only when present.

    ``attachments`` (the participant's structured media) and ``location`` (a geographic point the participant
    shared) ride WITH the text the same way — validated here (the shared media list-level caps; a
    ``LocationElement`` is self-validating) BEFORE any state is written, stored on the record's
    ``inbound_attachments``/``inbound_location`` (shed records included), and surfaced to a tool
    target's payload under the stable ``attachments``/``location`` keys only when present.

    A blank/whitespace-only ``text`` is refused with :class:`BlankInboundTextError` before
    any state is written — there is nothing to run a turn on.
    """
    refuse_turn_while_reloading()
    checked_params = _checked_params(params)
    checked_form = _checked_form(form)
    checked_form_tag = _checked_form_tag(form_tag, form=checked_form)
    checked_attachments = _checked_attachments(attachments)
    checked_location = _checked_location(location)
    checked_locale = normalize_optional_locale(locale)
    if not text.strip():
        raise BlankInboundTextError(
            f"channel {channel!r} inbound {provider_message_id!r} carries blank text; nothing to run a turn on"
        )
    channel_identity = canonical_address(our_identity)
    address = canonical_address(client_address)
    cap_bucket = canonical_address(cap_key)
    route = await _resolve_channel_route(channel, channel_identity)
    multichannel = await _multichannel_context(
        route,
        address=address,
        accountable=cap_bucket,
    )
    thread = await _resolve_thread(route, multichannel, address)
    thread_id = thread.thread_id
    store = cache.get_conversations_manager().records

    owner = await store.get_inbound_owner(channel, provider_message_id)
    if owner is not None:
        # Redelivery of a message already accepted: return the prior turn's id.
        return owner
    inbound_reply_to = (
        None
        if reply_to_medium_message_id is None
        else await resolve_reply_to(
            store,
            channel=channel,
            our_identity=channel_identity,
            client_address=address,
            thread_id=thread_id,
            medium_message_id=reply_to_medium_message_id,
        )
    )

    message_id = str(uuid4())
    admission = get_turn_caps().admit_address(
        _channel_bucket_key(route.route_name, cap_bucket), route.turns_per_hour_override
    )
    if admission is AddressAdmission.SHED_WITH_REPLY:
        return await _shed_with_reply(
            store,
            route=route,
            channel=channel,
            message_id=message_id,
            thread_id=thread_id,
            person=thread.person,
            client_address=address,
            text=text,
            provider_message_id=provider_message_id,
            medium_message_id=medium_message_id,
            multichannel=multichannel is not None,
            form=checked_form,
            form_tag=checked_form_tag,
            attachments=checked_attachments,
            location=checked_location,
            locale=checked_locale,
            inbound_reply_to=inbound_reply_to,
        )
    if admission is AddressAdmission.SHED_SILENT:
        return await _shed_silently(
            store,
            route=route,
            channel=channel,
            message_id=message_id,
            thread_id=thread_id,
            client_address=address,
            text=text,
            provider_message_id=provider_message_id,
            medium_message_id=medium_message_id,
            multichannel=multichannel is not None,
            form=checked_form,
            form_tag=checked_form_tag,
            attachments=checked_attachments,
            location=checked_location,
            locale=checked_locale,
            inbound_reply_to=inbound_reply_to,
        )

    return await _accept_for_turn(
        store,
        route=route,
        channel=channel,
        message_id=message_id,
        thread_id=thread_id,
        client_address=address,
        text=text,
        provider_message_id=provider_message_id,
        medium_message_id=medium_message_id,
        multichannel=multichannel,
        params=checked_params,
        form=checked_form,
        form_tag=checked_form_tag,
        attachments=checked_attachments,
        location=checked_location,
        locale=checked_locale,
        inbound_reply_to=inbound_reply_to,
    )


async def _accept_for_turn(
    store: ConversationRecordStore,
    *,
    route: ConversationRoute,
    channel: str,
    message_id: str,
    thread_id: str,
    client_address: str,
    text: str,
    provider_message_id: str,
    medium_message_id: str | None,
    multichannel: _Multichannel | None = None,
    params: dict[str, str] | None = None,
    form: dict[str, Any] | None = None,
    form_tag: str | None = None,
    attachments: list[MediaItem] | None = None,
    location: LocationElement | None = None,
    locale: str | None = None,
    inbound_reply_to: ReplyTo | None = None,
) -> str:
    """Commit an admitted channel message to a turn in the one order that keeps the inbound claim sound.

    The release-less order is: read the thread's mode, a read that can raise, reserve the
    per-thread FIFO slot (the last gate that can refuse, and it refuses with nothing written),
    persist the intake record with the inbound claim and the thread-mode refresh in one atomic
    step, schedule the turn. Losing the claim means a concurrent attempt committed first: nothing
    was written, so this one releases its slot and returns the winner's id.
    """
    caps = get_turn_caps()
    inbound_mode = await effective_mode(route, thread_id)
    caps.reserve_thread_slot(thread_id)
    intake_token = uuid4().hex
    intake = _new_record(
        route=route,
        message_id=message_id,
        thread_id=thread_id,
        client_address=client_address,
        caller_principal=None,
        provider_message_id=provider_message_id,
        inbound_message_id=medium_message_id,
        inbound_text=text,
        inbound_params=params or None,
        inbound_form=form,
        inbound_form_tag=form_tag,
        inbound_attachments=attachments,
        inbound_location=location,
        inbound_reply_to=inbound_reply_to,
        inbound_locale=locale,
        inbound_mode=inbound_mode,
        multichannel=multichannel is not None,
        delivery_status=DeliveryStatus.ACCEPTED,
    )
    try:
        owner = await store.create_record(
            intake,
            route=route,
            intake_token=intake_token,
            claim_key=store.settings.keyspace.dedupe_key(channel, provider_message_id),
            refresh_mode=True,
        )
    except asyncio.CancelledError:
        # A cancelled task cannot await the round-trips the resolution needs, so it is
        # handed to a fresh task.
        caps.release_thread_slot(thread_id)
        _spawn_intake_resolution(message_id)
        raise
    except Exception:
        # The claim may have been APPLIED with only its reply lost, so the record is
        # resolved against its inbound pair now instead of waiting out its intake lease.
        caps.release_thread_slot(thread_id)
        await _resolve_stranded_intake(message_id)
        raise
    if owner != message_id:
        caps.release_thread_slot(thread_id)
        return owner

    await _schedule_turn(
        caps,
        route=route,
        intake=intake,
        text=text,
        intake_token=intake_token,
        deliver_on_completion=True,
        multichannel=multichannel,
        params=params,
        form=form,
        form_tag=form_tag,
        attachments=attachments,
        location=location,
    )
    return message_id


async def _shed_with_reply(
    store: ConversationRecordStore,
    *,
    route: ConversationRoute,
    channel: str,
    message_id: str,
    thread_id: str,
    person: Person | None,
    client_address: str,
    text: str,
    provider_message_id: str,
    medium_message_id: str | None,
    multichannel: bool,
    form: dict[str, Any] | None = None,
    form_tag: str | None = None,
    attachments: list[MediaItem] | None = None,
    location: LocationElement | None = None,
    locale: str | None = None,
    inbound_reply_to: ReplyTo | None = None,
) -> str:
    """Answer an over-limit address with its one paid slow-down reply, in the turn path's order.

    The record is persisted at ``accepted`` under an intake lease with the inbound pair claimed
    in the same atomic step, and only then does the guarded transition make it deliverable. A
    record the delivery machine drives must never stand behind an unclaimed pair. No turn runs,
    so no thread slot is reserved.
    """
    intake_token = uuid4().hex
    intake = _new_record(
        route=route,
        message_id=message_id,
        thread_id=thread_id,
        client_address=client_address,
        caller_principal=None,
        provider_message_id=provider_message_id,
        inbound_message_id=medium_message_id,
        inbound_text=text,
        inbound_form=form,
        inbound_form_tag=form_tag,
        inbound_attachments=attachments,
        inbound_location=location,
        inbound_reply_to=inbound_reply_to,
        inbound_locale=locale,
        multichannel=multichannel,
        delivery_status=DeliveryStatus.ACCEPTED,
    )
    try:
        owner = await store.create_record(
            intake,
            route=route,
            intake_token=intake_token,
            claim_key=store.settings.keyspace.dedupe_key(channel, provider_message_id),
        )
    except asyncio.CancelledError:
        _spawn_intake_resolution(message_id)
        raise
    except Exception:
        # The claim may have been APPLIED with only its reply lost, so the record is
        # resolved against its inbound pair now instead of waiting out its intake lease.
        await _resolve_stranded_intake(message_id)
        raise
    if owner != message_id:
        return owner
    locales = await conversation_locales(route, thread_id=thread_id, person=person, inbound_locale=locale)
    completed = _outcome_record(
        intake,
        _ResolvedOutcome(parts=[_text_part(resolved_reply_texts(route, locales).text("slow_down"))]),
        route,
        locales=locales,
        target_action="none",
        target=(route.target_kind, route.target_name),
        unseen_pending=None,
    )
    outcome = await store.complete_turn(completed)
    if outcome != 1:
        raise RuntimeError(
            f"conversations: shed record {message_id} is no longer at intake (complete_turn answered {outcome}); "
            "its outcome was resolved elsewhere and the slow-down reply is discarded"
        )
    spawn_delivery(message_id)
    return message_id


async def _shed_silently(
    store: ConversationRecordStore,
    *,
    route: ConversationRoute,
    channel: str,
    message_id: str,
    thread_id: str,
    client_address: str,
    text: str,
    provider_message_id: str,
    medium_message_id: str | None,
    multichannel: bool,
    form: dict[str, Any] | None = None,
    form_tag: str | None = None,
    attachments: list[MediaItem] | None = None,
    location: LocationElement | None = None,
    locale: str | None = None,
    inbound_reply_to: ReplyTo | None = None,
) -> str:
    """Drop a message from an address already given its slow-down reply this window.

    Leaves a terminal ``shed`` record. The claim behind that record is what makes a provider
    redelivery resolve to it instead of buying the address another turn.
    """
    record = _new_record(
        route=route,
        message_id=message_id,
        thread_id=thread_id,
        client_address=client_address,
        caller_principal=None,
        provider_message_id=provider_message_id,
        inbound_message_id=medium_message_id,
        inbound_text=text,
        inbound_form=form,
        inbound_form_tag=form_tag,
        inbound_attachments=attachments,
        inbound_location=location,
        inbound_reply_to=inbound_reply_to,
        inbound_locale=locale,
        multichannel=multichannel,
        delivery_status=DeliveryStatus.SHED,
        error=f"address {client_address!r} was over its rate cap after a prior slow-down reply",
    )
    owner = await store.create_record(
        record,
        route=route,
        claim_key=store.settings.keyspace.dedupe_key(channel, provider_message_id),
    )
    if owner != message_id:
        return owner
    logger.warning(
        "conversations: address %r on route %r is over its rate cap; message dropped after a prior slow-down reply",
        client_address,
        route.route_name,
    )
    return message_id
