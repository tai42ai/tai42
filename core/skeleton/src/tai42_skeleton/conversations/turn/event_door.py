"""The doors of a structured event, a turn on an existing thread.

``submit_event`` takes an event as its caller built it; ``accept_reaction`` builds one from a participant's emoji
on a message.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import NamedTuple
from uuid import uuid4

from tai42_contract.channels import MessageReactionIn
from tai42_contract.conversations import (
    ConversationEvent,
    ConversationEventSubmission,
    ConversationRoute,
    ReactionRateLimitedError,
    conversation_door_kind,
)

from tai42_skeleton.conversations import cache
from tai42_skeleton.conversations.address import canonical_address
from tai42_skeleton.conversations.caps import AddressAdmission, TurnCaps, get_turn_caps
from tai42_skeleton.conversations.mode import effective_mode
from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus
from tai42_skeleton.conversations.person_thread import _held_addresses, newest_person_route_record
from tai42_skeleton.conversations.records import ConversationRecordStore
from tai42_skeleton.conversations.reply_to import resolve_reply_to
from tai42_skeleton.conversations.thread_ids import RouteThreadId, parse_thread_id, person_thread_id
from tai42_skeleton.conversations.turn.admission import admit_caller, refuse_turn_while_reloading
from tai42_skeleton.conversations.turn.api_wait import ApiSubmitResult, _api_wait_or_callback
from tai42_skeleton.conversations.turn.errors import (
    ConversationRouteResolutionError,
    ThreadAddressUnknownError,
    ThreadNotFoundError,
    UnauthenticatedApiCallerError,
)
from tai42_skeleton.conversations.turn.keys import _api_address_principal, _reaction_bucket_key
from tai42_skeleton.conversations.turn.record import _new_record
from tai42_skeleton.conversations.turn.redrive import _resolve_stranded_intake
from tai42_skeleton.conversations.turn.routing import (
    _Multichannel,
    _multichannel_context,
    _resolve_channel_route,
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

    ``caller_principal`` is MANDATORY: it is the authorizing principal recorded on the event
    (``submitted_by``) and, outside a deferred call of a pending save, the accountable party the
    rate cap buckets on; a deferred call is counted on the conversation it enters. Admission runs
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
    thread = await _resolve_event_thread(store, route, submission, caller_principal)
    submitted = await _submit_on_thread(
        store,
        route,
        thread,
        submission.event,
        submitted_by=caller_principal,
        admit=lambda caps: admit_caller(caps, route, caller_principal, thread.thread_id),
    )
    if submitted.completed is None or conversation_door_kind(route.door) == "channel":
        # An event accepted before runs nothing. A channel-target event delivers to the thread's
        # address on completion, exactly as the channel door does. Either way the caller gets the
        # accepted id back.
        return ApiSubmitResult(message_id=submitted.message_id, thread_id=thread.thread_id, answer=None)
    wait_seconds = get_turn_caps().clamp_sync_wait(submission.wait_seconds, route)
    return await _api_wait_or_callback(
        submitted.completed, submitted.message_id, thread.thread_id, wait_seconds, client_connected
    )


async def accept_reaction(
    channel: str, our_identity: str, client_address: str, cap_key: str, reaction: MessageReactionIn
) -> None:
    """Run a participant's emoji on a message, or its removal, as a ``reaction`` event on their thread.

    See :meth:`AppConversations.accept_reaction`. While a config reload holds the reload gate it refuses first with
    :class:`~tai42_contract.errors.ServerReloadingError` (retriable), before any read or write. An address with no
    thread on the route raises :class:`ThreadNotFoundError`.
    """
    refuse_turn_while_reloading()
    channel_identity = canonical_address(our_identity)
    address = canonical_address(client_address)
    cap_bucket = canonical_address(cap_key)
    route = await _resolve_channel_route(channel, channel_identity)
    multichannel = await _multichannel_context(route, address=address, accountable=cap_bucket)
    store = cache.get_conversations_manager().records
    thread_id = await _address_conversation(store, route, multichannel, address)
    message = await resolve_reply_to(
        store,
        channel=channel,
        our_identity=channel_identity,
        client_address=address,
        thread_id=thread_id,
        medium_message_id=reaction.medium_message_id,
    )
    event = ConversationEvent(
        event_id=reaction.event_id,
        kind="reaction",
        payload={
            "emoji": reaction.emoji,
            "removed": reaction.removed,
            "participant": reaction.participant,
            "message": message.model_dump(mode="json"),
        },
    )

    def _admit(caps: TurnCaps) -> None:
        rate = caps.effective_rate(route.turns_per_hour_override)
        if caps.admit_address(_reaction_bucket_key(route.route_name, cap_bucket), rate) is not AddressAdmission.ADMIT:
            raise ReactionRateLimitedError(
                f"the reactions of {cap_bucket!r} are over their rate cap of {rate}/hour on route {route.route_name!r}"
            )

    await _submit_on_thread(
        store,
        route,
        _EventThread(thread_id, address, None, multichannel),
        event,
        submitted_by=None,
        admit=_admit,
    )


class _SubmittedEvent(NamedTuple):
    """The turn an event runs as; ``completed`` is ``None`` where the event had been accepted before."""

    message_id: str
    completed: asyncio.Future[ConversationRecord] | None


async def _submit_on_thread(
    store: ConversationRecordStore,
    route: ConversationRoute,
    thread: _EventThread,
    event: ConversationEvent,
    *,
    submitted_by: str | None,
    admit: Callable[[TurnCaps], None],
) -> _SubmittedEvent:
    """Admit ``event`` on ``thread``, record it durably under its ``event_id`` claim and schedule its turn.

    ``admit`` takes the event's place under the hourly cap or raises. It runs only for an event no turn owns yet,
    and before anything is written, so a refused event leaves its ``event_id`` free.
    """
    # Cheap read-check before any admission write: an already-claimed event returns the
    # owning turn's identity and runs nothing (idempotency).
    owner = await store.get_event_owner(route.route_name, event.event_id)
    if owner is not None:
        return _SubmittedEvent(owner, None)

    message_id = str(uuid4())
    caps = get_turn_caps()
    admit(caps)
    inbound_mode = await effective_mode(route, thread.thread_id)
    caps.reserve_thread_slot(thread.thread_id)
    intake_token = uuid4().hex
    intake = _new_record(
        route=route,
        message_id=message_id,
        thread_id=thread.thread_id,
        client_address=thread.client_address,
        caller_principal=thread.caller_principal,
        provider_message_id=None,
        inbound_text="",
        inbound_kind="event",
        inbound_event=event.model_dump(mode="json"),
        inbound_mode=inbound_mode,
        submitted_by=submitted_by,
        delivery_status=DeliveryStatus.ACCEPTED,
        multichannel=thread.multichannel is not None,
    )
    try:
        # The record, the event claim and the thread-mode refresh land in one atomic step,
        # mirroring the channel door: an owner id always names a durable record, and a lost
        # claim writes nothing.
        claimed_owner = await store.create_record(
            intake,
            route=route,
            intake_token=intake_token,
            claim_key=store.settings.keyspace.event_dedupe_key(route.route_name, event.event_id),
            refresh_mode=True,
        )
    except asyncio.CancelledError:
        caps.release_thread_slot(thread.thread_id)
        _spawn_intake_resolution(message_id)
        raise
    except Exception:
        caps.release_thread_slot(thread.thread_id)
        await _resolve_stranded_intake(message_id)
        raise
    if claimed_owner != message_id:
        caps.release_thread_slot(thread.thread_id)
        return _SubmittedEvent(claimed_owner, None)

    completed = await _schedule_turn(
        caps,
        route=route,
        intake=intake,
        text="",
        intake_token=intake_token,
        deliver_on_completion=conversation_door_kind(route.door) == "channel",
        multichannel=thread.multichannel,
    )
    return _SubmittedEvent(message_id, completed)
