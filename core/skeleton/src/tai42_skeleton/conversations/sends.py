"""The one recorder of a message the platform sends outside a turn's reply.

Every such send (``notify_user``, an ask, a platform notice, a channel plugin's own send) goes
through :func:`recorded_send`: the send record is written in ``sending`` before the send goes
out, the send runs, and the record is completed from the send's :class:`SendOutcome` or ended
``failed`` / ``outcome_unknown``. A send record is never re-sent.

A send is attributed to the thread an inbound from its participant would use: the route bound to
the send's channel and identity, then the participant's thread on it (the linked person's
thread for a linked address). A send inside a turn to that turn's own participant is placed in
the turn's thread and names the turn in ``turn_message_id``. A session's own send (its ask)
names the session as its target, so the thread reads it as the session's own output. A send
with no route, or on a deployment with no conversations store, is outside any conversation and
goes out unrecorded.

A send made on a named route is that route's: once the record is begun the connection the route names
is read for the route's owner and the send goes as the route's identity, the account that connection
is of. A refused connection, and a send begun as another identity than the route's (the route moved
meanwhile), end the record ``failed`` with nothing sent.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from tai42_contract.channels import Channel, ChannelAddress, ChannelDeliveryError, ChannelNotification, SendOutcome
from tai42_contract.conversations import AnswerPart, ChannelConversationRoute, channel_door, door_channel
from tai42_contract.interactions import MediaItem
from tai42_contract.monitoring import MonitoringLevel
from tai42_kit.utils.error_text import named_error_text

from tai42_skeleton.channels.registry import resolve_channel
from tai42_skeleton.conversations import cache
from tai42_skeleton.conversations.address import canonical_address
from tai42_skeleton.conversations.delivery_tasks import _confirm_after_grace, _spawn
from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus
from tai42_skeleton.conversations.outbound_order import ordered_send
from tai42_skeleton.conversations.record_send import SendEndStatus, SendPlacement, send_placement_warning
from tai42_skeleton.conversations.route_connection import RouteConnectionRefusedError, read_route_connection
from tai42_skeleton.conversations.send_media import SendClaim, open_send_claim, resolved_address, send_route
from tai42_skeleton.conversations.send_models import AskSend, SentBy, SentMessage
from tai42_skeleton.conversations.send_scope import send_scope
from tai42_skeleton.conversations.settings import conversations_settings
from tai42_skeleton.conversations.turn.routing import _multichannel_context, _resolve_thread
from tai42_skeleton.conversations.turn_lead import turn_lead_record
from tai42_skeleton.monitoring import get_monitoring

if TYPE_CHECKING:
    from tai42_contract.conversations import ConversationRoute

    from tai42_skeleton.conversations.records import ConversationRecordStore

logger = logging.getLogger(__name__)


@dataclass
class SendAttempts:
    """An ask's delivery attempts, as its retry loop reports them to the recorder.

    The loop calls :meth:`start` just before each medium call and :meth:`failed` when that call
    raises; a call that returns or is cancelled leaves the mark as it is, so ``in_flight`` is
    true exactly while a medium call runs, and stays true when a cancellation lands inside one.
    """

    count: int = 0
    timed_out: list[int] = field(default_factory=list)
    in_flight: bool = False
    last_error: str | None = None

    def start(self) -> None:
        """Mark one more attempt as going out."""
        self.count += 1
        self.in_flight = True

    def returned(self) -> None:
        """Clear the in-flight mark of an attempt whose medium call returned."""
        self.in_flight = False

    def failed(self, error: BaseException, *, timed_out: bool) -> None:
        """Record the current attempt's failure; ``timed_out`` when it passed its bound unanswered."""
        self.in_flight = False
        self.last_error = named_error_text(error)
        if timed_out:
            self.timed_out.append(self.count)

    def end_status(self) -> SendEndStatus:
        """How the record ends by the attempt history: unknown once an attempt timed out, else failed."""
        return DeliveryStatus.OUTCOME_UNKNOWN if self.timed_out else DeliveryStatus.FAILED

    def ask(self, ask: AskSend) -> AskSend:
        """``ask`` carrying the attempts as they stand."""
        return ask.model_copy(update={"attempts": self.count, "timed_out_attempts": list(self.timed_out)})


@dataclass(frozen=True)
class _Placement:
    """Where a send is attributed: its route, thread, address and the turn it ran inside.

    ``multichannel`` states whether the route's target has it on.
    """

    route: ConversationRoute
    our_identity: str
    client_address: str
    thread_id: str
    turn_message_id: str | None
    multichannel: bool


def notification_part(notification: ChannelNotification) -> AnswerPart:
    """The :class:`AnswerPart` a notification's content surface records as."""
    content = AnswerPart.model_fields.keys() - {"delivery_text"}
    return AnswerPart.model_validate({name: getattr(notification, name) for name in content})


def notification_media(notification: ChannelNotification) -> list[MediaItem]:
    """The media a notification carries, as its record names them."""
    return _parts_media([notification_part(notification)])


def _route_identity(route: ConversationRoute) -> str:
    if route.our_identity is None:
        raise RuntimeError(f"conversations: channel route {route.route_name!r} carries no our_identity")
    return route.our_identity


async def _attribute(store: ConversationRecordStore, route: ConversationRoute, address: str) -> _Placement:
    """The thread of ``address`` on ``route``, or the ambient turn's own thread when it is that turn's participant."""
    client_address = canonical_address(address)
    multichannel = await _multichannel_context(route, address=client_address, accountable=client_address)
    thread_id = (await _resolve_thread(route, multichannel, client_address)).thread_id
    turn_message_id = None
    lead = await turn_lead_record(store)
    if lead is not None and lead.route_name == route.route_name and lead.client_address == client_address:
        thread_id = lead.thread_id
        turn_message_id = lead.message_id
    return _Placement(
        route=route,
        our_identity=_route_identity(route),
        client_address=client_address,
        thread_id=thread_id,
        turn_message_id=turn_message_id,
        multichannel=multichannel is not None,
    )


def _answer_fields(parts: list[AnswerPart], *, multichannel: bool) -> tuple[str, list[AnswerPart] | None]:
    from tai42_skeleton.conversations.turn.record import _answer_fields as answer_fields

    return answer_fields(parts, multichannel=multichannel)


def _parts_media(parts: list[AnswerPart]) -> list[MediaItem]:
    from tai42_skeleton.conversations.turn.message_media import parts_media

    return parts_media(parts)


def _begin_record(
    placement: _Placement,
    *,
    message_id: str,
    channel: str,
    parts: list[AnswerPart],
    sent_by: SentBy,
    ask: AskSend | None,
    session_id: str | None,
) -> ConversationRecord:
    answer, answer_parts = _answer_fields(parts, multichannel=placement.multichannel)
    now = time.time()
    return ConversationRecord(
        message_id=message_id,
        route_name=placement.route.route_name,
        door=channel_door(channel),
        thread_id=placement.thread_id,
        client_address=placement.client_address,
        our_identity=placement.our_identity,
        origin="send",
        sent_by=sent_by,
        turn_message_id=placement.turn_message_id,
        multichannel=placement.multichannel,
        inbound_text="",
        answer_status="answered",
        answer=answer,
        answer_parts=answer_parts,
        delivery_status=DeliveryStatus.SENDING,
        ask=ask,
        target_kind=None if session_id is None else "session",
        target_name=session_id,
        created_at=now,
        updated_at=now,
    )


def _who(record: ConversationRecord) -> str:
    return f"send record {record.message_id} on {door_channel(record.door)} to {record.client_address}"


def _log_placement(record: ConversationRecord, placement: SendPlacement) -> None:
    warning = send_placement_warning(record, placement)
    if warning is not None:
        logger.warning("conversations: %s", warning)
    elif placement.code == -2:
        logger.error(
            "conversations: %s was no longer sending (%s) when its send answered; its settle deadline passed "
            "during the send and the record keeps %s",
            _who(record),
            placement.detail,
            placement.detail,
        )


def _log_early_receipts(record: ConversationRecord, placement: SendPlacement) -> None:
    """One line per message of ``record`` the channel reported before the send returned."""
    for provider_message_id, status in placement.receipts.items():
        if status is DeliveryStatus.FAILED:
            logger.error(
                "conversations: %s: the channel reported message %r FAILED before the send returned; the record is "
                "written %s",
                _who(record),
                provider_message_id,
                placement.detail,
            )
        else:
            logger.info(
                "conversations: %s: the channel reported message %r delivered before the send returned",
                _who(record),
                provider_message_id,
            )


async def _complete(
    store: ConversationRecordStore,
    begun: ConversationRecord,
    route: ConversationRoute,
    outcome: SendOutcome,
    ask: AskSend | None,
) -> None:
    """Complete ``begun`` from ``outcome``, re-attributed by the outcome's address on the begin route.

    A completion write that fails is logged at ERROR with the sent ids and marked on the active
    span, never raised: the medium accepted the send, and a raise would make the caller send it
    again. The row stays ``sending`` and the settle ends it ``outcome_unknown``.
    """
    ids = list(outcome.message_ids)
    try:
        if canonical_address(outcome.our_identity) != begun.our_identity:
            logger.error(
                "conversations: %s: the send reported identity %r, not the identity %r it was begun from; "
                "the record keeps its begin route %r",
                _who(begun),
                outcome.our_identity,
                begun.our_identity,
                route.route_name,
            )
        placement = await _attribute(store, route, outcome.address)
        completed = begun.model_copy(
            update={
                "client_address": placement.client_address,
                "thread_id": placement.thread_id,
                "turn_message_id": placement.turn_message_id,
                "sends": [SentMessage(part=0, chars=len(begun.answer or ""), provider_message_ids=ids)] if ids else [],
                "ask": ask if ask is not None else begun.ask,
                "updated_at": time.time(),
            }
        )
        result = await store.complete_send_record(completed, route=route)
    except Exception as exc:
        logger.exception(
            "conversations: %s: the send was accepted with ids %r but its record could not be completed; it stays "
            "sending until the settle ends it outcome_unknown",
            _who(begun),
            ids,
        )
        get_monitoring().writer.update_current_span(
            level=MonitoringLevel.ERROR,
            status_message=f"{_who(begun)} not completed after the send was accepted: {named_error_text(exc)}",
        )
        return
    _log_placement(completed, result)
    _log_early_receipts(completed, result)
    if result.code in (0, 1) and result.detail == DeliveryStatus.PROVISIONAL.value:
        _spawn(_confirm_after_grace(completed.message_id, store.settings.delivery_grace_seconds))


async def _end(
    store: ConversationRecordStore,
    begun: ConversationRecord,
    *,
    status: SendEndStatus,
    error: str,
    ask: AskSend | None,
) -> None:
    """End ``begun`` as ``status`` in its begin thread; a failing end write is logged at ERROR, never raised.

    The send's own result (its error or cancellation) is what the caller gets; the row stays
    ``sending`` and the settle ends it ``outcome_unknown``.
    """
    record = begun if ask is None else begun.model_copy(update={"ask": ask})
    try:
        result = await store.end_send_record(record, status=status, error=error)
    except Exception:
        logger.exception(
            "conversations: %s: its end as %s could not be written; it stays sending until the settle ends it "
            "outcome_unknown",
            _who(begun),
            status.value,
        )
        return
    _log_placement(record, result)


def _check_ask(ask: AskSend | None, attempts: SendAttempts | None) -> None:
    if (ask is None) != (attempts is None):
        raise ValueError("an ask send is recorded with its attempts, and only an ask send carries them")


async def route_sender(route: ConversationRoute, channel: str) -> str:
    """The identity a send of ``channel`` on ``route`` goes as, the route's connection read for its owner.

    A route naming no connection has none to read. A connection the owner cannot use raises a
    non-retryable :class:`ChannelDeliveryError` with the refusal's own text; so does a route moved to
    another door, which has no identity on ``channel``.
    """
    if route.door != channel_door(channel):
        raise ChannelDeliveryError(
            f"route {route.route_name} answers on {route.door} now, not on {channel_door(channel)}", retryable=False
        )
    if isinstance(route, ChannelConversationRoute) and route.connection_id is not None:
        try:
            await read_route_connection(route.connection_id, route.owner)
        except RouteConnectionRefusedError as refusal:
            raise ChannelDeliveryError(refusal.text, retryable=False) from refusal
    return _route_identity(route)


async def require_sender(route: ConversationRoute, channel: str, our_identity: str) -> None:
    """Refuse a send of ``channel`` begun as ``our_identity`` where ``route`` sends as another or not at all."""
    sender = await route_sender(route, channel)
    if canonical_address(our_identity) != sender:
        raise ChannelDeliveryError(
            f"route {route.route_name} answers for {sender} now; the send was begun as {our_identity}", retryable=False
        )


async def recorded_send(
    *,
    channel: str,
    channel_obj: Channel,
    address: ChannelAddress,
    parts: list[AnswerPart],
    sent_by: SentBy,
    send: Callable[[], Awaitable[SendOutcome | None]],
    bound: float,
    ask: AskSend | None = None,
    attempts: SendAttempts | None = None,
    session_id: str | None = None,
    claim: SendClaim | None = None,
    route_name: str | None = None,
) -> SendOutcome | None:
    """Record ``send`` as a send record, record first, and return what it returned.

    ``channel_obj`` is the channel named ``channel``, as the caller resolved it.
    ``address`` is the channel's pre-send address (``Channel.resolve_address``); it places a send
    that reports no outcome. ``bound`` is the send's bound: the recorder holds a recorded single
    send to it, and the settle deadline is the begin time plus ``bound`` plus the delivery claim lease.
    A receipt hold inside a single send does not count against ``bound`` and moves the settle
    deadline to the same distance from its end. A single send past ``bound`` ends
    ``outcome_unknown`` and raises a non-retryable :class:`ChannelDeliveryError`, so no caller retry
    sends it twice.

    An ask passes its :class:`AskSend` and the :class:`SendAttempts` its retry loop reports to;
    ``send`` is that whole loop, which bounds each attempt itself and returns ``None`` when the
    question was answered or gone before an attempt succeeded. Its record ends by its attempts.
    ``session_id`` names the session whose own words the send carries; its record names that
    session as its target.

    ``claim`` is the claim its caller opened on the media the send names, before it wrote anything of the send; with
    none, the recorder opens it from ``parts``. It is settled once the record is written, before anything is sent, and
    released where the send ends first; a media the send may not name refuses it with nothing written or sent.

    ``route_name`` names the route the send is made on: the record is that route's, and before anything is
    sent the route's connection is read (:func:`route_sender`) and ``address`` must be of the route's identity.
    With none, the route the address's identity finds serves the record alone and no connection is read.

    A send with no route, or with no conversations store, goes out unrecorded and unbounded.
    With a store, a send on a channel that confirms delivery by receipt first holds for the
    participant's previous outbound message (:func:`~tai42_skeleton.conversations.outbound_order.ordered_send`),
    recorded or not; an ask holds once, before its first attempt.
    Raises what the send raised, unchanged; a failure to write the ``sending`` record raises
    before anything is sent.
    """
    _check_ask(ask, attempts)
    if claim is None:
        claim = await open_send_claim(_parts_media(parts), channel=channel, resolve_address=resolved_address(address))
    try:
        if conversations_settings().in_memory:
            logger.debug("conversations: no conversations store; %s send on %r goes out unrecorded", sent_by, channel)
            return await send()
        store = cache.get_conversations_manager().records
        return await ordered_send(
            store,
            channel_obj,
            channel_name=channel,
            our_identity=canonical_address(address.our_identity),
            client_address=canonical_address(address.address),
            own_previous=None,
            send=lambda: _record_and_send(
                store,
                channel=channel,
                address=address,
                parts=parts,
                sent_by=sent_by,
                send=send,
                bound=bound,
                ask=ask,
                attempts=attempts,
                session_id=session_id,
                claim=claim,
                route_name=route_name,
            ),
        )
    finally:
        await claim.release()


async def _record_and_send(
    store: ConversationRecordStore,
    *,
    channel: str,
    address: ChannelAddress,
    parts: list[AnswerPart],
    sent_by: SentBy,
    send: Callable[[], Awaitable[SendOutcome | None]],
    bound: float,
    ask: AskSend | None,
    attempts: SendAttempts | None,
    session_id: str | None,
    claim: SendClaim,
    route_name: str | None,
) -> SendOutcome | None:
    """Write the send record, run ``send`` under it and complete the record; with no route, send unrecorded."""
    if route_name is not None:
        route = await cache.get_conversations_manager().get_route(route_name)
    else:
        route = claim.route or await send_route(channel, address.our_identity)
    if route is None:
        logger.debug(
            "conversations: no channel route for %r identity %r; %s send goes out unrecorded",
            channel,
            address.our_identity,
            sent_by,
        )
        return await send()
    placement = await _attribute(store, route, address.address)
    begun = _begin_record(
        placement,
        message_id=claim.message_id,
        channel=channel,
        parts=parts,
        sent_by=sent_by,
        ask=ask,
        session_id=session_id,
    )
    settle_deadline = begun.created_at + bound + store.settings.delivery_claim_lease_seconds
    await store.begin_send_record(begun, route=route, settle_deadline=settle_deadline)
    await claim.settle()
    if route_name is not None:
        try:
            await require_sender(route, channel, address.our_identity)
        except BaseException as exc:
            ended = None if ask is None or attempts is None else attempts.ask(ask)
            await _end(store, begun, status=DeliveryStatus.FAILED, error=named_error_text(exc), ask=ended)
            raise
    if ask is not None and attempts is not None:
        return await _run_ask(store, begun, route, send, ask, attempts)
    return await _run_single(store, begun, route, send, bound)


async def _run_single(
    store: ConversationRecordStore,
    begun: ConversationRecord,
    route: ConversationRoute,
    send: Callable[[], Awaitable[SendOutcome | None]],
    bound: float,
) -> SendOutcome:
    async def _keep_settle() -> None:
        deadline = time.time() + bound + store.settings.delivery_claim_lease_seconds
        if not await store.extend_settle_deadline(begun.message_id, deadline):
            logger.warning(
                "conversations: %s: the send record was no longer sending when its settle deadline was extended "
                "during the send",
                _who(begun),
            )

    clock: asyncio.Timeout | None = None
    try:
        async with send_scope(bound, _keep_settle) as clock:
            outcome = await send()
    except TimeoutError as exc:
        if clock is None or not clock.expired():
            await _end(store, begun, status=DeliveryStatus.FAILED, error=named_error_text(exc), ask=None)
            raise
        error = f"the send did not answer within {bound:g}s; the outcome is unknown"
        logger.warning("conversations: %s: %s; not re-sent", _who(begun), error)
        await _end(store, begun, status=DeliveryStatus.OUTCOME_UNKNOWN, error=error, ask=None)
        raise ChannelDeliveryError(
            f"{_who(begun)}: {error}; it may have reached the participant and is not retried",
            retryable=False,
        ) from exc
    except Exception as exc:
        await _end(store, begun, status=DeliveryStatus.FAILED, error=named_error_text(exc), ask=None)
        raise
    except BaseException as exc:
        error = (
            f"the send was cancelled while the medium call was in flight ({named_error_text(exc)}); "
            "the outcome is unknown"
        )
        logger.warning("conversations: %s: %s; not re-sent", _who(begun), error)
        await _end(store, begun, status=DeliveryStatus.OUTCOME_UNKNOWN, error=error, ask=None)
        raise
    if outcome is None:
        raise RuntimeError(f"{_who(begun)}: the send returned no outcome; only an ask's loop may")
    await _complete(store, begun, route, outcome, None)
    return outcome


def _warn_timed_out(record: ConversationRecord, ask: AskSend, attempts: SendAttempts, what: str) -> None:
    if attempts.timed_out:
        logger.warning(
            "conversations: %s for interaction %s: delivery attempts %s timed out unanswered; %s",
            _who(record),
            ask.interaction_id,
            attempts.timed_out,
            what,
        )


async def _end_by_history(
    store: ConversationRecordStore,
    begun: ConversationRecord,
    ask: AskSend,
    attempts: SendAttempts,
    *,
    error: str,
) -> None:
    status = attempts.end_status()
    _warn_timed_out(begun, ask, attempts, "the participant may have received the question")
    await _end(store, begun, status=status, error=error, ask=attempts.ask(ask))


async def _run_ask(
    store: ConversationRecordStore,
    begun: ConversationRecord,
    route: ConversationRoute,
    send: Callable[[], Awaitable[SendOutcome | None]],
    ask: AskSend,
    attempts: SendAttempts,
) -> SendOutcome | None:
    try:
        outcome = await send()
    except Exception as exc:
        await _end_by_history(store, begun, ask, attempts, error=named_error_text(exc))
        raise
    except BaseException as exc:
        if attempts.in_flight:
            error = (
                f"the ask was cancelled while delivery attempt {attempts.count} was in flight "
                f"({named_error_text(exc)}); the outcome is unknown"
            )
            logger.warning("conversations: %s: %s; not re-sent", _who(begun), error)
            _warn_timed_out(begun, ask, attempts, "the participant may have received the question")
            await _end(store, begun, status=DeliveryStatus.OUTCOME_UNKNOWN, error=error, ask=attempts.ask(ask))
        else:
            last = attempts.last_error or "no attempt went out"
            await _end_by_history(
                store, begun, ask, attempts, error=f"{last}; the ask was then cancelled ({named_error_text(exc)})"
            )
        raise
    if outcome is None:
        # The question was answered or gone before an attempt succeeded; with no attempt sent, the
        # history is empty and the record ends ``failed``: nothing reached the medium.
        error = attempts.last_error or "no delivery attempt went out: the question was answered or gone first"
        await _end_by_history(store, begun, ask, attempts, error=error)
        return None
    _warn_timed_out(begun, ask, attempts, "the participant may have received the question more than once")
    await _complete(store, begun, route, outcome, attempts.ask(ask))
    return outcome


async def send_recorded(
    *,
    channel: str,
    our_identity: str,
    client_address: str,
    content: AnswerPart,
    send: Callable[[], Awaitable[SendOutcome]],
) -> SendOutcome:
    """Record a send a channel plugin makes itself as a ``channel`` send record, and return its outcome.

    ``our_identity`` and ``client_address`` are the plugin's pre-send address; the send is made on the
    route ``our_identity`` finds, where one stands, and bounded by ``delivery_send_timeout_seconds``.
    """
    route = None if conversations_settings().in_memory else await send_route(channel, our_identity)
    outcome = await recorded_send(
        channel=channel,
        channel_obj=resolve_channel(channel),
        address=ChannelAddress(our_identity=our_identity, address=client_address),
        parts=[content],
        sent_by="channel",
        send=send,
        bound=conversations_settings().delivery_send_timeout_seconds,
        route_name=None if route is None else route.route_name,
    )
    if outcome is None:
        raise RuntimeError(f"channel {channel!r} send returned no outcome")
    return outcome


__all__ = [
    "SendAttempts",
    "notification_media",
    "notification_part",
    "recorded_send",
    "require_sender",
    "route_sender",
    "send_recorded",
]
