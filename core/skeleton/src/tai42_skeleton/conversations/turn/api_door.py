"""The authed API door ``submit_api_message`` and its route lookup."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any
from uuid import uuid4

from tai42_contract.conversations import ConversationRoute, conversation_door_kind
from tai42_contract.interactions import LocationElement, MediaItem
from tai42_contract.locale import normalize_optional_locale

from tai42_skeleton.conversations import cache
from tai42_skeleton.conversations.address import canonical_address
from tai42_skeleton.conversations.caps import AddressAdmission, AddressRateLimitedError, get_turn_caps
from tai42_skeleton.conversations.models import DeliveryStatus
from tai42_skeleton.conversations.reply_to import resolve_api_reply_to
from tai42_skeleton.conversations.turn.admission import refuse_turn_while_reloading
from tai42_skeleton.conversations.turn.api_wait import ApiSubmitResult, _api_wait_or_callback
from tai42_skeleton.conversations.turn.errors import ConversationRouteResolutionError, UnauthenticatedApiCallerError
from tai42_skeleton.conversations.turn.inbound_checks import (
    _checked_attachments,
    _checked_form,
    _checked_form_tag,
    _checked_location,
    _checked_params,
)
from tai42_skeleton.conversations.turn.keys import _api_bucket_key, _api_client_address
from tai42_skeleton.conversations.turn.message_media import claimed_message_media, message_media_ids
from tai42_skeleton.conversations.turn.record import _new_record
from tai42_skeleton.conversations.turn.routing import _multichannel_context, _resolve_thread
from tai42_skeleton.conversations.turn.schedule import _schedule_turn


async def submit_api_message(
    route_name: str,
    external_user_id: str,
    text: str,
    caller_principal: str | None,
    wait_seconds: int,
    params: dict[str, str] | None = None,
    form: dict[str, Any] | None = None,
    attachments: list[MediaItem] | None = None,
    location: LocationElement | None = None,
    locale: str | None = None,
    form_tag: str | None = None,
    reply_to_message_id: str | None = None,
    *,
    client_connected: Callable[[], Awaitable[bool]],
) -> ApiSubmitResult:
    """Accept one authed API-door message and run its turn.

    ``wait_seconds`` (clamped here to the route's ``sync_wait_max_seconds``, ``0`` for the
    pure-async path) bounds a sync wait: a turn that finishes inside it answers in the
    ``200`` with the callback suppressed, otherwise the door returns ``202`` and the answer
    is POSTed to the callback. The inline ``200`` is claimed only while ``client_connected``
    reports the caller still connected; a hung-up caller's answer is left to the route's
    callback (or its terminal poll record) instead of written to a closed socket.

    While a config reload holds the reload gate it refuses first with
    :class:`~tai42_contract.errors.ServerReloadingError` (retriable), before any write.

    Admission runs in the channel door's order — rate cap, thread reservation, intake
    record — inside the record's claim on the message's media, so a refusal writes nothing,
    drops every claim, and a returned ``message_id`` always names a durable record.
    ``external_user_id`` is matched VERBATIM after a whitespace trim: two spellings are two
    threads.

    ``caller_principal`` is MANDATORY: it qualifies the thread (so no caller can reach
    another's conversation memory by naming its ``external_user_id``) and it alone keys the
    rate bucket (so the cap bounds the accountable party, not a value the caller picks).

    Non-empty ``params`` are kept on the record and reach the turn's payload under ``params``; ``None``/empty
    leave the turn without a ``params`` block. The door validates their bounds before submit;
    this seam runs only a cheap isinstance sweep against its in-process caller.

    ``form`` is the structured participant submission riding WITH ``text``
    (``ConversationMessage.form``), carried with the same record + payload semantics the
    channel door has: transport-bounds-checked here (defensively — the door's body model
    already validated it), stored on the record's ``inbound_form``, and surfaced to a tool
    target's payload under ``form`` only when present. ``attachments`` and ``location``
    (``ConversationMessage.attachments``/``.location``) ride WITH ``text`` under the SAME
    record + payload semantics — validated defensively here, stored on the record's
    ``inbound_attachments``/``inbound_location``, and surfaced to a tool target's payload under
    the stable ``attachments``/``location`` keys only when present. An attachment naming a media
    of this platform is claimed by the record; on an agent or a session target any other url
    refuses the write.

    ``form_tag`` (``ConversationMessage.form_tag``) is the caller-set opaque per-send tag echoed
    back WITH a form submission under the SAME posture: bounded and refused without a ``form``
    here (``_checked_form_tag``), stored on the record's ``inbound_form_tag``, and surfaced to a
    tool target's payload under the stable ``form_tag`` key only when present.

    ``reply_to_message_id`` (``ConversationMessage.reply_to_message_id``) is the platform
    ``message_id`` of a message this conversation delivered that this one replies to. It is
    resolved against this thread's record into the record's ``inbound_reply_to`` and a tool
    target's payload ``reply_to``: the text delivered under that id, ``not_found`` for a record
    of another thread. A store error while resolving propagates with nothing written.
    """
    refuse_turn_while_reloading()
    checked_params = _checked_params(params)
    checked_form = _checked_form(form)
    checked_form_tag = _checked_form_tag(form_tag, form=checked_form)
    checked_attachments = _checked_attachments(attachments)
    checked_location = _checked_location(location)
    checked_locale = normalize_optional_locale(locale)
    if caller_principal is None or not caller_principal.strip():
        raise UnauthenticatedApiCallerError(
            f"api conversation route {route_name!r} needs an accountable caller principal and this "
            "deployment resolved none"
        )
    address = canonical_address(external_user_id)
    route = await _get_api_route(route_name)
    media_ids = message_media_ids(route, checked_attachments)
    client_address = _api_client_address(caller_principal, address)
    multichannel = await _multichannel_context(route, address=client_address, accountable=caller_principal)
    thread_id = (await _resolve_thread(route, multichannel, client_address)).thread_id
    store = cache.get_conversations_manager().records
    inbound_reply_to = (
        None
        if reply_to_message_id is None
        else await resolve_api_reply_to(store, thread_id=thread_id, message_id=reply_to_message_id)
    )
    message_id = str(uuid4())

    caps = get_turn_caps()
    async with claimed_message_media(media_ids, message_id=message_id, principal=caller_principal):
        admission = caps.admit_address(
            _api_bucket_key(route.route_name, caller_principal), route.turns_per_hour_override
        )
        if admission is not AddressAdmission.ADMIT:
            effective_rate = caps.effective_rate(route.turns_per_hour_override)
            raise AddressRateLimitedError(
                f"caller {caller_principal!r} is over its rate cap of "
                f"{effective_rate}/hour on route {route.route_name!r}; "
                "retry after a short wait"
            )
        caps.reserve_thread_slot(thread_id)
        intake_token = uuid4().hex
        intake = _new_record(
            route=route,
            message_id=message_id,
            thread_id=thread_id,
            client_address=client_address,
            caller_principal=caller_principal,
            provider_message_id=None,
            inbound_text=text,
            inbound_params=checked_params or None,
            inbound_form=checked_form,
            inbound_form_tag=checked_form_tag,
            inbound_attachments=checked_attachments,
            inbound_location=checked_location,
            inbound_reply_to=inbound_reply_to,
            inbound_locale=checked_locale,
            multichannel=multichannel is not None,
            delivery_status=DeliveryStatus.ACCEPTED,
        )
        try:
            await store.create_record(intake, route=route, intake_token=intake_token, refresh_mode=True)
        except BaseException:
            caps.release_thread_slot(thread_id)
            raise

    completed = await _schedule_turn(
        caps,
        route=route,
        intake=intake,
        text=text,
        intake_token=intake_token,
        deliver_on_completion=False,
        multichannel=multichannel,
        params=checked_params,
        form=checked_form,
        form_tag=checked_form_tag,
        attachments=checked_attachments,
        location=checked_location,
    )

    return await _api_wait_or_callback(
        completed, message_id, thread_id, caps.clamp_sync_wait(wait_seconds, route), client_connected
    )


async def _get_api_route(route_name: str) -> ConversationRoute:
    route = await cache.get_conversations_manager().get_route(route_name)
    if route is None or conversation_door_kind(route.door) != "api":
        raise ConversationRouteResolutionError(f"no api conversation route named {route_name!r}")
    return route
