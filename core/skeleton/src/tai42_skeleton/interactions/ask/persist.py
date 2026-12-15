"""Persisting a new question: build the durable ``InteractionRequest`` and write it to the store.

On a fresh connection, substitute media, reserve the concurrency slot and write the
question to the store.
"""

from __future__ import annotations

from typing import Any, Literal

from tai42_contract.interactions import AnswerFormat, InteractionRequest, MediaItem
from tai42_contract.tools import current_call_chain
from tai42_kit.clients.impl.redis import RedisClient

from tai42_skeleton.access_control.user import acting_key
from tai42_skeleton.access_control.write_audience import Addressee
from tai42_skeleton.interactions.media import substitute_media
from tai42_skeleton.interactions.origin import get_interaction_origin
from tai42_skeleton.interactions.store import InteractionStore
from tai42_skeleton.settings.public_base_url import public_base_url_settings

from .errors import InteractionLimitError
from .park import AsyncParkBinding
from .timing import CallbackTicket, DeadlineWindow


def build_request(
    *,
    interaction_id: str,
    group: str,
    question: str,
    fmt: AnswerFormat,
    format_payload: dict[str, Any] | None,
    reaction_tool: str | None = None,
    on_mismatch: Any,
    reply_to: str,
    window: DeadlineWindow,
    sensitive: bool,
    channel: str | None,
    recipient: str | None,
    sender_identity: str | None = None,
    addressee: Addressee | None,
    stored_media: list[MediaItem] | None,
    park_binding: AsyncParkBinding,
    mode: Literal["sync", "async"],
    expiry_at: Any,
    to: Literal["user", "caller"],
    payload: dict[str, Any] | None,
    on_expiry: Literal["kill", "resume"],
    session: str | None = None,
) -> InteractionRequest:
    """Build the durable ``InteractionRequest`` for the question.

    Carries its answer format + payload, the digression policy/notice, the deadline window,
    the delivery channel/recipient/sending identity, the addressee (``audience`` and its kind), the
    addressing (``to``/``payload``), the expiry disposition, the stored media, and (for an async
    park) the resolved continuation binding plus the run's captured delivery identity + address.
    """
    return InteractionRequest(
        interaction_id=interaction_id,
        group_id=group,
        question=question,
        answer_format=fmt,
        format_payload=format_payload,
        # The reacting form's handler tool NAME (None for a static form); the skeleton
        # wires the run, the request only carries the name. The model's own validator
        # enforces reaction-iff-async-FORM and the handler<->triggers pairing.
        reaction_tool=reaction_tool,
        to=to,
        payload=payload,
        on_expiry=on_expiry,
        # The per-ask digression policy rides the durable record for attribution; the ladder reads
        # it off the Correlation the channel parks.
        on_mismatch=on_mismatch,
        reply_to=reply_to,
        created_at=window.created_at,
        timeout_at=window.timeout_at,
        sensitive=sensitive,
        channel=channel,
        recipient=recipient,
        sender_identity=sender_identity,
        audience=addressee.principal if addressee is not None else None,
        audience_kind=addressee.kind if addressee is not None else None,
        # The key the raising run is bound as, off its bound identity; None for an account-bound run.
        key=acting_key(),
        # The session whose ask this is; None for an ask of a run that is no session.
        session=session,
        # Origin of the raising run (a background tool-run id), read from the
        # contextvar the run binds; None outside a bound tool run.
        origin=get_interaction_origin(),
        media=stored_media,
        # Async park: the sentinel-returning discipline plus the generic continuation
        # resolved up front (both None for a sync ask). The model's own validator
        # enforces continuation-iff-async.
        mode=mode,
        continuation_tool=park_binding.continuation_tool,
        continuation_identity=park_binding.continuation_identity,
        continuation_state_context=park_binding.continuation_state_context,
        # The door's caller-ask landing, captured across the park so the resume re-establishes it.
        caller_ask_landing=park_binding.caller_ask_landing,
        # The live call chain WITHOUT the ask-performing frame (the innermost entry,
        # this ask's own tool dispatch), so a resume restores the parking run's chain
        # and never re-adds the ask frame. Empty outside any tool/agent frame.
        asked_by=list(current_call_chain()[:-1]),
        # The RUN's captured delivery identity + address (both None for a sync ask, whose
        # binding is empty); every ask of a run stores the SAME pair, no ``to`` branch.
        run_delivery_id=park_binding.run_delivery_id,
        delivery=park_binding.delivery,
        # The door's merged binding + the run input it saw + the door id, captured at park time so
        # the deferred UPDATES apply once at the run's real terminal. All None when the run carried
        # no state binding (and for a sync ask, whose binding is empty).
        deferred_binding=park_binding.deferred_binding,
        run_input=park_binding.run_input,
        door_id=park_binding.door_id,
        # The chained calls the parking run is nested under (empty for a sync ask, whose binding is
        # empty), so the platform admits the run's chain re-entry from inside its drive of this park.
        chain_keys=list(park_binding.chain_keys),
        # The output stages of the preset dispatches the park sits under, applied where each one's
        # result reappears after the resume (None for a sync ask, whose binding is empty).
        deferred_output_stages=park_binding.deferred_output_stages,
        expiry_at=expiry_at,
    )


async def persist_question(
    store: InteractionStore,
    window: DeadlineWindow,
    callback: CallbackTicket | None,
    park_binding: AsyncParkBinding,
    *,
    interaction_id: str,
    group: str,
    question: str,
    fmt: AnswerFormat,
    format_payload: dict[str, Any] | None,
    reaction_tool: str | None = None,
    on_mismatch: Any,
    reply_to: str,
    sensitive: bool,
    channel: str | None,
    recipient: str | None,
    sender_identity: str | None = None,
    addressee: Addressee | None,
    media: list[MediaItem | dict[str, Any]] | None,
    mode: Literal["sync", "async"],
    expiry_at: Any,
    to: Literal["user", "caller"],
    payload: dict[str, Any] | None,
    on_expiry: Literal["kill", "resume"],
    session: str | None = None,
) -> list[MediaItem] | None:
    """Open the persist connection, substitute media, build the request, reserve the slot, and write it.

    Reserves the concurrency slot under ``max_concurrent`` (raising
    ``InteractionLimitError`` at the cap). A park for a run that was taken down is refused by the
    store with :class:`~tai42_contract.interactions.ParkRunTakenDownError`, and a session's ask
    the machinery holds withdrawn with :class:`~tai42_skeleton.interactions.store.AskWithdrawnError`; each
    propagates out of the ask. Returns the stored media list (the same items the
    durable record and any channel delivery carry). Reads the interactions settings at each use,
    never keeping an instance across an await.
    """
    from tai42_skeleton.interactions import helper

    async with helper.client_ctx(RedisClient, helper.interactions_settings().redis) as r:
        # A data:image is decoded once and stored BY REFERENCE before the request is
        # built, so the durable record carries a served reference the inbox renders,
        # never the inline bytes. The media keys start at ``idle_ttl`` and ``add``
        # extends them to the group horizon. https/link items pass through unchanged.
        # A channel ask must carry an ABSOLUTE served url (a relative reference is
        # unfetchable off-origin), so pass ``base_url`` when a channel is set
        # (``TAI_PUBLIC_BASE_URL`` is already hard-required whenever a channel is set);
        # an inbox-only ask keeps the relative same-origin url.
        stored_media = (
            await substitute_media(
                store,
                r,
                media,
                helper.interactions_settings().idle_ttl_seconds,
                base_url=public_base_url_settings().base_url if channel is not None else None,
            )
            if media is not None
            else None
        )
        request = build_request(
            interaction_id=interaction_id,
            group=group,
            question=question,
            fmt=fmt,
            format_payload=format_payload,
            reaction_tool=reaction_tool,
            on_mismatch=on_mismatch,
            reply_to=reply_to,
            window=window,
            sensitive=sensitive,
            channel=channel,
            recipient=recipient,
            sender_identity=sender_identity,
            addressee=addressee,
            stored_media=stored_media,
            park_binding=park_binding,
            mode=mode,
            expiry_at=expiry_at,
            to=to,
            payload=payload,
            on_expiry=on_expiry,
            session=session,
        )
        ticket = callback.ticket if callback is not None else None
        ticket_ttl = callback.ticket_ttl if callback is not None else None
        # Concurrency guard (all formats), addressed by ``to`` to its OWN cap and open
        # index: a caller ask reserves from ``max_concurrent_caller`` and the caller open
        # zset, a user ask from ``max_concurrent`` and the user open zset — the two are
        # independent, so a full caller cap never refuses a user ask and vice versa.
        # ``reserve_open_slot`` prunes stale open members, refuses at the cap, and reserves
        # this question's open-index member in ONE atomic step; a reserved slot means
        # ``add`` must skip re-adding it (``open_member_reserved=True``). ``to`` also drives
        # ``add``'s ``to`` denormalization onto the state hash, which the read/answer
        # surfaces gate on.
        cap = (
            helper.interactions_settings().max_concurrent_caller
            if to == "caller"
            else helper.interactions_settings().max_concurrent
        )
        # The RUN's captured out-of-band address, denormalized onto the state hash alongside the
        # run's ``run_delivery_id``, so the answer path copies both onto the continuation-due
        # record and the reaper's detached redelivery binds the run's address + delivery identity
        # without re-reading the request. Both ``None`` for a sync ask or a run started at a
        # receiver-less door.
        delivery = park_binding.delivery
        if cap is not None:
            reserved = await store.reserve_open_slot(r, request, cap, to=to)
            if not reserved:
                cap_name = "max_concurrent_caller" if to == "caller" else "max_concurrent"
                raise InteractionLimitError(f"ask refused: already at the {cap_name} limit ({cap})")
            await store.add(
                r,
                request,
                helper.interactions_settings().idle_ttl_seconds,
                ticket=ticket,
                ticket_ttl=ticket_ttl,
                open_member_reserved=True,
                continuation_fingerprint=park_binding.continuation_fingerprint,
                thread_id=park_binding.park_thread_id,
                to=to,
                delivery=delivery,
                run_delivery_id=park_binding.run_delivery_id,
            )
        else:
            await store.add(
                r,
                request,
                helper.interactions_settings().idle_ttl_seconds,
                ticket=ticket,
                ticket_ttl=ticket_ttl,
                continuation_fingerprint=park_binding.continuation_fingerprint,
                thread_id=park_binding.park_thread_id,
                to=to,
                delivery=delivery,
                run_delivery_id=park_binding.run_delivery_id,
            )
    return stored_media
