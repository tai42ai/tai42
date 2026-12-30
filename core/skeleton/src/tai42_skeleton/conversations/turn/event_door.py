"""The event door ``submit_event`` — a structured event as a turn on an existing thread."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import NamedTuple
from uuid import uuid4

from tai42_contract.conversations import ConversationEventSubmission, ConversationRoute, conversation_door_kind

from tai42_skeleton.conversations import cache
from tai42_skeleton.conversations.address import canonical_address
from tai42_skeleton.conversations.caps import AddressAdmission, AddressRateLimitedError, get_turn_caps
from tai42_skeleton.conversations.models import DeliveryStatus
from tai42_skeleton.conversations.person_thread import _held_addresses, newest_person_route_record
from tai42_skeleton.conversations.records import ConversationRecordStore
from tai42_skeleton.conversations.thread_ids import RouteThreadId, parse_thread_id, person_thread_id
from tai42_skeleton.conversations.turn.admission import refuse_turn_while_reloading
from tai42_skeleton.conversations.turn.api_wait import ApiSubmitResult, _api_wait_or_callback
from tai42_skeleton.conversations.turn.errors import (
    ConversationRouteResolutionError,
    ThreadAddressUnknownError,
    ThreadNotFoundError,
    UnauthenticatedApiCallerError,
)
from tai42_skeleton.conversations.turn.keys import _api_address_principal, _api_bucket_key
from tai42_skeleton.conversations.turn.record import _new_record
from tai42_skeleton.conversations.turn.redrive import _resolve_stranded_intake
from tai42_skeleton.conversations.turn.routing import (
    _Multichannel,
    _multichannel_context,
    _resolve_thread,
    resolve_listed_thread,
)
from tai42_skeleton.conversations.turn.schedule import _schedule_turn, _spawn_intake_resolution


async def _get_event_route(route_name: str) -> ConversationRoute:
    """The route the event door runs on, whatever its door (channel or api) and its target kind.

    A missing route is refused as unresolved (404).
    """
    route = await cache.get_conversations_manager().get_route(route_name)
    if route is None:
        raise ConversationRouteResolutionError(f"no conversation route named {route_name!r}")
    return route


class _EventThread(NamedTuple):
    """The conversation an event enters: where it is delivered, whose api thread it is and its multichannel context.

    ``caller_principal`` is the principal the api address belongs to, ``None`` on a channel route.
    """

    thread_id: str
    client_address: str
    caller_principal: str | None
    multichannel: _Multichannel | None


def _as_listed(route: ConversationRoute, named: str) -> str:
    """``named`` as the route's thread listing shows it: a channel's trimmed, an api route's as it is.

    An api route's end-user id may hold outer spaces.
    """
    return canonical_address(named) if conversation_door_kind(route.door) == "channel" else named


async def _resolve_event_thread(
    store: ConversationRecordStore,
    route: ConversationRoute,
    submission: ConversationEventSubmission,
    caller_principal: str,
) -> _EventThread:
    """Resolve the EXISTING conversation an event enters, by the thread or the address the listing shows.

    A missing one raises :class:`ThreadNotFoundError` (404): an event never mints a thread.
    """
    if submission.thread_id is not None:
        thread_id, client_address = await _event_conversation(store, route, _as_listed(route, submission.thread_id))
        multichannel = await _multichannel_context(route, address=client_address, accountable=caller_principal)
    else:
        client_address = _as_listed(route, submission.address or "")
        multichannel = await _multichannel_context(route, address=client_address, accountable=caller_principal)
        thread_id = await _address_conversation(store, route, multichannel, client_address)
    record_caller_principal = (
        _api_address_principal(client_address) if conversation_door_kind(route.door) == "api" else None
    )
    return _EventThread(thread_id, client_address, record_caller_principal, multichannel)


async def _address_conversation(
    store: ConversationRecordStore, route: ConversationRoute, multichannel: _Multichannel | None, address: str
) -> str:
    """The thread the conversation of ``address`` goes by on ``route``.

    A linked person's exists by the person's row for the address on the route, with no record in it yet; every other
    one by the route's list.
    """
    thread = await _resolve_thread(route, multichannel, address)
    if thread.person is not None and thread.thread_id == person_thread_id(thread.person.person_id):
        exists = (route.route_name, address) in _held_addresses(thread.person)
    else:
        exists = await store.thread_exists(route.route_name, thread.thread_id)
    if not exists:
        raise ThreadNotFoundError(f"no thread for address on conversation route {route.route_name!r}")
    return thread.thread_id


async def _event_conversation(
    store: ConversationRecordStore, route: ConversationRoute, listed_id: str
) -> tuple[str, str]:
    """The ``(thread_id, client_address)`` of the conversation the thread ``listed_id`` of ``route`` stands for now.

    The thread must be live on the route's index: it has a readable record, a send record included. The event goes to
    the address the listed thread names, else to the one the conversation names, else to where the person last wrote
    from on the route; a person who wrote from none they still hold raises :class:`ThreadAddressUnknownError` (400).
    """
    not_found = f"no thread {listed_id!r} on conversation route {route.route_name!r}"
    if await store.latest_thread_record(route.route_name, listed_id) is None:
        raise ThreadNotFoundError(not_found)
    listed = parse_thread_id(listed_id)
    conversation = await resolve_listed_thread(route, listed)
    if conversation is None:
        raise ThreadNotFoundError(not_found)
    thread_id = conversation.thread_id
    for named in (listed, parse_thread_id(thread_id)):
        if isinstance(named, RouteThreadId):
            return thread_id, named.client_address
    if conversation.person is not None:
        newest = await newest_person_route_record(store, conversation.person, route.route_name, thread_id, listed_id)
        if newest is not None:
            return thread_id, newest.client_address
    raise ThreadAddressUnknownError(
        f"thread {listed_id} holds no message from the participant to address the event to; submit the event by address"
    )


async def submit_event(
    route_name: str,
    submission: ConversationEventSubmission,
    caller_principal: str | None,
    *,
    client_connected: Callable[[], Awaitable[bool]],
) -> ApiSubmitResult:
    """Run a structured event as a turn ON an existing thread of ``route_name``.

    The event enters the thread's FIFO exactly like an inbound message — reserve the thread
    slot, persist a durable event record, run the route's target AS the route's runs_as key —
    and its answer is delivered by the TARGET route's door: a channel route texts the
    thread's address, an api route POSTs the route's signed callback (or returns the answer
    inline within ``wait_seconds`` while ``client_connected`` reports the caller still
    connected — a hung-up caller's answer falls to the callback or its terminal poll record).
    On an agent or a session target the event is an input of the thread's session, as a message
    of the thread is, the session answering at the thread's address. It never mints a thread.

    While a config reload holds the reload gate it refuses first with
    :class:`~tai42_contract.errors.ServerReloadingError` (retriable), before any read or write.

    ``caller_principal`` is MANDATORY: it is the accountable party the rate cap buckets on
    and the authorizing principal recorded on the event (``submitted_by``). Admission runs
    in the channel door's order — a cheap owner read-check, the rate cap, the thread slot,
    the durable record, and the idempotency claim LAST — so a refused admission (an unknown
    thread, a rate cap, a full queue) writes nothing and never burns the ``event_id`` key: a
    redelivery of a rate-capped event runs cleanly, and a redelivery of an ACCEPTED one
    returns the original turn's ``message_id`` (``202``) and starts no second turn.
    """
    refuse_turn_while_reloading()
    if caller_principal is None or not caller_principal.strip():
        raise UnauthenticatedApiCallerError(
            f"event conversation route {route_name!r} needs an accountable caller principal and this "
            "deployment resolved none"
        )
    route = await _get_event_route(route_name)
    store = cache.get_conversations_manager().records
    thread_id, client_address, record_caller_principal, multichannel = await _resolve_event_thread(
        store, route, submission, caller_principal
    )
    event = submission.event
    event_id = event.event_id

    # Cheap read-check before any admission write: an already-claimed event returns the
    # owning turn's identity and runs nothing (idempotency).
    owner = await store.get_event_owner(route_name, event_id)
    if owner is not None:
        return ApiSubmitResult(message_id=owner, thread_id=thread_id, answer=None)

    message_id = str(uuid4())
    caps = get_turn_caps()
    admission = caps.admit_address(_api_bucket_key(route.route_name, caller_principal), route.turns_per_hour_override)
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
        caller_principal=record_caller_principal,
        provider_message_id=None,
        inbound_text="",
        inbound_kind="event",
        inbound_event=event.model_dump(mode="json"),
        submitted_by=caller_principal,
        delivery_status=DeliveryStatus.ACCEPTED,
        multichannel=multichannel is not None,
    )
    try:
        # The record, the event claim and the thread-mode refresh land in one atomic step,
        # mirroring the channel door: an owner id always names a durable record, and a lost
        # claim writes nothing.
        claimed_owner = await store.create_record(
            intake,
            route=route,
            intake_token=intake_token,
            claim_key=store.settings.keyspace.event_dedupe_key(route_name, event_id),
            refresh_mode=True,
        )
    except asyncio.CancelledError:
        caps.release_thread_slot(thread_id)
        _spawn_intake_resolution(message_id)
        raise
    except Exception:
        caps.release_thread_slot(thread_id)
        await _resolve_stranded_intake(message_id)
        raise
    if claimed_owner != message_id:
        caps.release_thread_slot(thread_id)
        return ApiSubmitResult(message_id=claimed_owner, thread_id=thread_id, answer=None)

    deliver_on_completion = conversation_door_kind(route.door) == "channel"
    completed = await _schedule_turn(
        caps,
        route=route,
        intake=intake,
        text="",
        intake_token=intake_token,
        deliver_on_completion=deliver_on_completion,
        multichannel=multichannel,
    )
    if deliver_on_completion:
        # A channel-target event delivers to the thread's address on completion, exactly as
        # the channel door does; the caller gets the accepted id back.
        return ApiSubmitResult(message_id=message_id, thread_id=thread_id, answer=None)
    wait_seconds = caps.clamp_sync_wait(submission.wait_seconds, route)
    return await _api_wait_or_callback(completed, message_id, thread_id, wait_seconds, client_connected)
