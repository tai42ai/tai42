"""Channel delivery with bounded retry.

Build the delivery frame, deliver within the ask's budget retrying typed-retryable failures with backoff,
on terminal failure prune the question and state the loud abandonment event, and on every exit report
the delivery over and complete the settle an end owes the channel.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from tai42_contract.channels import Channel, ChannelDelivery, ChannelDeliveryError, ChannelInputError, SendOutcome
from tai42_contract.conversations import AnswerPart
from tai42_contract.interactions import (
    AnswerFormat,
    FormData,
    FormPage,
    FormReactions,
    MediaItem,
    Wording,
)
from tai42_kit.clients import client_ctx
from tai42_kit.utils.error_text import error_text

from tai42_skeleton.channels.send_span import send_span
from tai42_skeleton.channels.settle import complete_owed_settle
from tai42_skeleton.conversations.send_media import SendClaim
from tai42_skeleton.conversations.send_models import AskSend
from tai42_skeleton.conversations.sends import SendAttempts, recorded_send
from tai42_skeleton.hooks.platform_events import emit_platform_event
from tai42_skeleton.interactions.settings import InteractionsSettings, interactions_settings
from tai42_skeleton.interactions.store import InteractionStore, PruneResult, ttl
from tai42_skeleton.tools.turn_budget import mark_parked_question

from .text_form import ask_text_form
from .timing import DeadlineWindow

logger = logging.getLogger(__name__)

# The platform-event topic emitted when a channel delivery of a question is
# TERMINALLY abandoned (retries exhausted / non-retryable / no budget left). Core
# states the fact; a deployment wires a hook (topic -> a tool such as notify_user, a
# ticket) in config to decide what an operator sees. It RIDES ALONGSIDE the unchanged
# raise that propagates the failure — it never replaces the error path.
DELIVERY_FAILED_EVENT_TOPIC = "interactions_delivery_failed"


@dataclass(frozen=True, slots=True)
class DeliveryFrames:
    """The frame a delivery sends first, and the frame a typed refusal of it falls to (``None``: none)."""

    first: ChannelDelivery
    fallback: ChannelDelivery | None


def retry_delay(exc: BaseException, attempt: int, remaining: float, settings: InteractionsSettings) -> float | None:
    """Seconds to wait before re-attempting a failed channel delivery, or ``None`` when it must not be retried.

    ``None`` covers a non-transient (or non-delivery) failure, the attempt budget spent, or too little of the
    ask's budget left for the wait itself. The delay is the exponential backoff off the configured base,
    widened to the medium's own ``retry_after`` when it asked for longer.
    """
    if not isinstance(exc, ChannelDeliveryError) or not exc.retryable:
        return None
    if attempt >= settings.delivery_max_attempts:
        return None
    delay = max(exc.retry_after or 0.0, settings.delivery_retry_backoff_seconds * 2 ** (attempt - 1))
    return delay if delay < remaining else None


async def prune(store: InteractionStore, interaction_id: str, group_id: str) -> PruneResult:
    """Prune an abandoned question on its OWN connection, never the cancelled BLPOP connection.

    The cancelled BLPOP connection is not safely reusable for a WATCH/MULTI. Returns
    ``prune_pending``'s result: ``"pruned"`` when it pruned, ``"answered"`` when an
    answer was already recorded, ``"gone"`` when the state key was already missing/expired.
    """
    from tai42_kit.clients.impl.redis import RedisClient

    async with client_ctx(RedisClient, interactions_settings().redis) as conn:
        return await store.prune_pending(conn, interaction_id, group_id)


async def prune_and_complete(store: InteractionStore, interaction_id: str, group_id: str) -> PruneResult:
    """:func:`prune` the question, then complete the settle a prune that withdrew it owes its channel."""
    from tai42_kit.clients.impl.redis import RedisClient

    async with client_ctx(RedisClient, interactions_settings().redis) as conn:
        result = await store.prune_pending(conn, interaction_id, group_id)
        if result == "pruned":
            await complete_owed_settle(conn, store, interaction_id)
        return result


async def report_delivery_over(store: InteractionStore, interaction_id: str, window: DeadlineWindow) -> None:
    """Mark ``interaction_id``'s channel delivery over, then complete the settle an end owes its channel.

    The mark is written before the owed settle is read, and an end writes what it owes before it
    reads the mark, so of an end and the delivery's exit at least one sees the other.
    """
    from tai42_kit.clients.impl.redis import RedisClient

    async with client_ctx(RedisClient, interactions_settings().redis) as conn:
        await store.mark_delivery_over(conn, interaction_id, ttl.instant_ms(window.timeout_at))
        await complete_owed_settle(conn, store, interaction_id)


async def report_left_undelivered(store: InteractionStore, interaction_id: str, window: DeadlineWindow) -> None:
    """Mark ``interaction_id``'s channel delivery over without a send; clear what is owed, the channel uncalled.

    Nothing was sent, so the channel holds nothing to settle.
    """
    from tai42_kit.clients.impl.redis import RedisClient

    async with client_ctx(RedisClient, interactions_settings().redis) as conn:
        await store.mark_delivery_over(conn, interaction_id, ttl.instant_ms(window.timeout_at))
        await store.clear_settle_due(conn, interaction_id)


async def _still_pending(store: InteractionStore, interaction_id: str) -> bool:
    """Whether the question is still pending, read on its own connection."""
    from tai42_kit.clients.impl.redis import RedisClient

    async with client_ctx(RedisClient, interactions_settings().redis) as conn:
        return await store.question_pending(conn, interaction_id)


async def emit_delivery_failed(*, channel: str, interaction_id: str, recipient: str | None, error: str) -> None:
    """Emit the ``interactions_delivery_failed`` platform event ONCE on a terminally abandoned question delivery.

    Fires when a channel delivery of a question has been TERMINALLY abandoned — the question pruned, nothing
    answered — alongside the unchanged raise that propagates the failure.

    Core states the fact; a deployment wires a hook on this topic (e.g. a ``notify_user``
    tool, a ticket) in config to decide what an operator sees. Best-effort: a
    hooks-manager failure is logged and swallowed so the event can never turn a loud
    delivery failure into a different error — the raise path stays exactly as it was.
    """
    payload = {
        "channel": channel,
        "interaction_id": interaction_id,
        "recipient": recipient,
        "error": error,
    }
    await emit_platform_event(
        DELIVERY_FAILED_EVENT_TOPIC,
        payload,
        failure_desc=f"for the abandoned delivery on channel {channel!r} interaction {interaction_id}",
    )


def form_pages(fmt: AnswerFormat, format_payload: dict[str, Any] | None) -> list[FormPage] | None:
    """The stepped pages of a form ask's payload, ``None`` where it carries none or the ask is no form."""
    pages = (format_payload or {}).get("pages") if fmt is AnswerFormat.FORM else None
    return None if pages is None else [FormPage.model_validate(page) for page in pages]


def build_delivery_frame(
    *,
    interaction_id: str,
    recipient: str | None,
    sender_identity: str | None = None,
    question: str,
    payload: dict[str, Any] | None,
    fmt: AnswerFormat,
    options: list[str] | None,
    format_payload: dict[str, Any] | None,
    stored_media: list[MediaItem] | None,
    on_mismatch: Any,
    callback_url: str,
    timeout_at: Any,
    sensitive: bool,
    time_zone: str | None = None,
) -> ChannelDelivery:
    """Build the frozen ``ChannelDelivery`` frame reused across delivery attempts.

    Carries the recipient and the sending identity (the conversation's, when the ask is delivered
    into the conversation the run answers), the ask's text form (:func:`~.text_form.ask_text_form`)
    + format + suggested options, a form's normalized schema/prefill/pages, the display media
    (served refs as the platform keeps them), the per-send ``wording`` catalogue, the digression policy, the answer
    sink — the callback URL, or an external ask's own URL, the one its person visits — the stored
    deadline, the time zone of the people asked and whether the answer is ``sensitive`` (its body not to be persisted).
    """
    fields = format_payload or {}
    is_form = fmt is AnswerFormat.FORM
    return ChannelDelivery(
        interaction_id=interaction_id,
        recipient=recipient,
        sender_identity=sender_identity,
        question=ask_text_form(question, payload),
        answer_format=fmt.value,
        # An empty list of suggested replies is no list, as the stored payload reads it.
        options=options or None,
        # For a form the normalized schema rides the delivery; the payload builder
        # already required and normalized it above (before any persist).
        schema=fields.get("schema") if is_form else None,
        # A form's per-send prefill/options and stepped pages ride the delivery too,
        # re-parsed from the payload the request already validated — the channel plugin
        # renders them into its own form surface. None for every other format.
        data=(FormData.model_validate(fields["data"]) if is_form and fields.get("data") is not None else None),
        pages=form_pages(fmt, format_payload),
        # A reacting form's triggers ride the delivery too, re-parsed from the payload the
        # request already validated, so the channel renders the reactive controls and routes
        # each trigger back as a reaction. None for a static form / non-form.
        reactions=(
            FormReactions.model_validate(fields["reactions"])
            if is_form and fields.get("reactions") is not None
            else None
        ),
        # The per-send ``wording`` catalogue rides the delivery too, re-parsed from the payload the
        # request already validated, so the channel draws the caller's words. Its admission is
        # re-checked on the frame against this format — the delivery frame is bounded exactly as the
        # ask. None otherwise.
        wording=(Wording.model_validate(fields["wording"]) if fields.get("wording") is not None else None),
        # The question's display media rides the delivery too — the SAME stored items, made
        # ready for the channel's reader at the send. None when the ask carried no media.
        media=stored_media,
        # The ladder's authoritative path: the channel copies this onto the ``Correlation`` it parks,
        # and the shared inbound-answer ladder reads it when the ask refuses a reply.
        on_mismatch=on_mismatch,
        callback_url=fields["url"] if fmt is AnswerFormat.EXTERNAL else callback_url,
        timeout_at=timeout_at,
        time_zone=time_zone,
        sensitive=sensitive,
    )


class DeliveryExpiredError(ChannelDeliveryError):
    """The ask's deadline passed before an attempt: nothing was sent, and nothing more is."""


def _refuse_expired(delivery_frame: ChannelDelivery, interaction_id: str) -> None:
    """Raise a terminal delivery error when the delivery's ``timeout_at`` has passed; nothing is sent.

    The one expired-delivery guard: :func:`deliver_with_retry` is the only caller of
    ``Channel.deliver``, so no channel carries its own.
    """
    if delivery_frame.timeout_at <= datetime.now(UTC):
        raise DeliveryExpiredError(
            f"interaction {interaction_id} already timed out "
            f"(timeout_at={delivery_frame.timeout_at.isoformat()}); nothing was sent",
            retryable=False,
        )


def _refused_by_the_channel(exc: BaseException) -> bool:
    """Whether ``exc`` is the channel's typed refusal of a frame at its send: a limit of the channel, never a fault."""
    if isinstance(exc, ChannelInputError):
        return True
    return isinstance(exc, ChannelDeliveryError) and not exc.retryable and not isinstance(exc, DeliveryExpiredError)


async def deliver_with_retry(
    channel_obj: Channel,
    frames: DeliveryFrames,
    store: InteractionStore,
    window: DeadlineWindow,
    *,
    channel: str,
    recipient: str | None,
    interaction_id: str,
    group: str,
    question: str,
    sensitive: bool,
    session_id: str | None = None,
    route_name: str | None = None,
    claim: SendClaim | None = None,
) -> None:
    """Deliver the question within the ask's budget, retrying typed-retryable failures with exponential backoff.

    All retries run inside the one monotonic ``deadline`` the answer wait shares. On terminal failure prune the
    question and re-raise loudly — UNLESS the reply already landed first (``answered``/``gone``), in which case
    fall through so the recorded answer is returned by the wait that follows.

    Each ``deliver`` is ONE send attempt; a failure the plugin typed as ``retryable``
    (a medium 5xx, a rate limit, a transport fault, a hung send) is re-attempted up to
    ``delivery_max_attempts``, and everything else fails on the first try. A deliver
    call that does not return within the remaining budget is itself a typed, retryable
    delivery failure — an unbounded await would block the caller forever with the
    question persisted.

    The whole ask is one ``ask`` send record of the conversation its participant is in,
    written before the first attempt and ended once, by the attempt that succeeded or by the
    attempt history (see :func:`~tai42_skeleton.conversations.sends.recorded_send`); an ask
    outside any conversation goes out unrecorded. The ask of the session ``session_id`` is
    recorded as that session's own words. ``route_name`` names the route the ask is sent on, whose
    connection the record's send reads; ``None`` is a send on no named route. The pre-send address is
    the channel's ``resolve_address`` over the frame's recipient and sending identity, the pair its
    ``deliver`` resolves; a target it refuses, and a refused connection, is a terminal failure before
    any attempt.

    The frames' media is made ready for the channel's reader once, at the send; the send record
    keeps the platform's own form.

    ``frames.first`` is sent; a typed refusal of it at its send (the channel's
    ``ChannelInputError``, or a ``ChannelDeliveryError`` that is not ``retryable``) falls to
    ``frames.fallback`` where there is one, sent by the same retry loop with its attempts counted
    afresh, inside the same send record and the same deadline. Any other end of a frame's send,
    and any failure of the fallback, is terminal.

    ``claim`` is the claim the ask's persist opened on the media it names, settled once the send
    record is written and released where the delivery ends first.

    The retry policy is read from the interactions settings at each decision, never kept across
    an await. Every attempt after the delivery's first reads whether the question is still pending
    and sends nothing more where it is not.

    Every exit — a send that succeeded, the fall-through, a terminal failure after its prune, a
    cancellation's unwind — reports the delivery over and completes the settle an end that
    committed while the delivery ran owes the channel (:func:`report_delivery_over`).
    """
    try:
        await _deliver(
            channel_obj,
            frames,
            store,
            window,
            channel=channel,
            recipient=recipient,
            interaction_id=interaction_id,
            group=group,
            question=question,
            sensitive=sensitive,
            session_id=session_id,
            route_name=route_name,
            claim=claim,
        )
    finally:
        if claim is not None:
            await claim.release()
        await report_delivery_over(store, interaction_id, window)


def _sent_part(frame: ChannelDelivery) -> AnswerPart:
    """The part an ask's send record carries: the text, the media and the form ``frame`` sends."""
    if frame.answer_format != AnswerFormat.FORM:
        return AnswerPart(message=frame.question, media=frame.media)
    return AnswerPart(
        message=frame.question,
        media=frame.media,
        schema=frame.schema,
        data=frame.data,
        pages=frame.pages,
        time_zone=frame.time_zone,
    )


async def _frames_for_reader(channel_obj: Channel, frames: DeliveryFrames) -> DeliveryFrames:
    """``frames`` with the ask's media, which both carry, made ready for the reader of ``channel_obj``."""
    # Deferred: the notify module imports the interactions package, which imports this one.
    from tai42_skeleton.channels.notify import prepare_channel_media

    if frames.first.media is None:
        return frames
    media = await prepare_channel_media(channel_obj, frames.first.media)

    def carrying(frame: ChannelDelivery) -> ChannelDelivery:
        return frame.model_copy(update={"media": media})

    return DeliveryFrames(
        first=carrying(frames.first), fallback=None if frames.fallback is None else carrying(frames.fallback)
    )


async def _deliver(
    channel_obj: Channel,
    frames: DeliveryFrames,
    store: InteractionStore,
    window: DeadlineWindow,
    *,
    channel: str,
    recipient: str | None,
    interaction_id: str,
    group: str,
    question: str,
    sensitive: bool,
    session_id: str | None,
    route_name: str | None,
    claim: SendClaim | None,
) -> None:
    """The body of :func:`deliver_with_retry`: the recorded send, its failure abandoning the question."""
    try:
        await _send_recorded(
            channel_obj,
            frames,
            store,
            window,
            channel=channel,
            recipient=recipient,
            interaction_id=interaction_id,
            sensitive=sensitive,
            session_id=session_id,
            route_name=route_name,
            claim=claim,
        )
    except BaseException as exc:
        if await _prune_and_report_failure(
            store,
            exc,
            interaction_id=interaction_id,
            group=group,
            question=question,
            sensitive=sensitive,
            channel=channel,
            recipient=recipient,
        ):
            raise


async def _send_recorded(
    channel_obj: Channel,
    frames: DeliveryFrames,
    store: InteractionStore,
    window: DeadlineWindow,
    *,
    channel: str,
    recipient: str | None,
    interaction_id: str,
    sensitive: bool,
    session_id: str | None,
    route_name: str | None,
    claim: SendClaim | None,
) -> None:
    """Resolve the address and run the frames' retry loops inside the ask's one send record."""
    loop = asyncio.get_running_loop()
    address = await channel_obj.resolve_address(recipient, frames.first.sender_identity)
    attempts = SendAttempts()

    async def send_frame(frame: ChannelDelivery) -> SendOutcome | None:
        return await _attempt_loop(
            channel_obj,
            frame,
            store,
            window,
            attempts,
            channel=channel,
            recipient=recipient,
            interaction_id=interaction_id,
        )

    async def send() -> SendOutcome | None:
        ready = await _frames_for_reader(channel_obj, frames)
        try:
            return await send_frame(ready.first)
        except Exception as exc:
            if ready.fallback is None or not _refused_by_the_channel(exc):
                raise
            logger.warning(
                "channel %r refused the form of interaction %s (%s); sending the link to its question card",
                channel,
                interaction_id,
                exc,
            )
        return await send_frame(ready.fallback)

    await recorded_send(
        channel=channel,
        channel_obj=channel_obj,
        address=address,
        parts=[_sent_part(frames.first)],
        sent_by="ask",
        send=send,
        bound=max(window.deadline - loop.time(), 0.0),
        ask=AskSend(interaction_id=interaction_id, answer_format=frames.first.answer_format, sensitive=sensitive),
        attempts=attempts,
        session_id=session_id,
        route_name=route_name,
        claim=claim,
    )


async def _attempt_loop(
    channel_obj: Channel,
    delivery_frame: ChannelDelivery,
    store: InteractionStore,
    window: DeadlineWindow,
    attempts: SendAttempts,
    *,
    channel: str,
    recipient: str | None,
    interaction_id: str,
) -> SendOutcome | None:
    """The retry loop of :func:`deliver_with_retry` over one frame, reporting each attempt to ``attempts``.

    Returns the outcome of the attempt that succeeded, or ``None`` when an attempt after the
    delivery's first found the question no longer pending (an end beat it); raises the failure no
    retry is left for.
    """
    loop = asyncio.get_running_loop()
    attempt = 0
    retry_in: float | None = None
    # The failure the send span already decided, so the loop reuses that one decision
    # (one clock read) and the span and the loop never disagree at the deadline edge.
    decided: BaseException | None = None

    def decide(exc: BaseException) -> bool:
        nonlocal retry_in, decided
        retry_in = retry_delay(exc, attempt, window.deadline - loop.time(), interactions_settings())
        decided = exc
        return retry_in is not None

    while True:
        attempt += 1
        decided = None
        try:
            if retry_in is not None:
                await asyncio.sleep(retry_in)
            # The delivery's first attempt follows the persist that made the question pending.
            if attempts.count and not await _still_pending(store, interaction_id):
                logger.info(
                    "interaction %s ended before the channel %r delivery's next attempt; nothing more is sent",
                    interaction_id,
                    channel,
                )
                return None
            # Read after any backoff wait, so a deadline that passed during it is refused too.
            _refuse_expired(delivery_frame, interaction_id)
            # Each attempt is bounded by what is left of the budget: a plugin that
            # consumes it is hung. Tier 1 of the send-outcome monitoring layer: one
            # ``send:<channel>`` span per delivery ATTEMPT (the retry loop makes
            # distinct sends); the attempt's ids ride its send record, so no tier-2
            # receipt index is written here.
            attempt_timeout = window.deadline - loop.time()
            with send_span(channel, recipient=recipient, attempt=attempt, retry_decision=decide):
                attempts.start()
                try:
                    outcome = await asyncio.wait_for(channel_obj.deliver(delivery_frame), timeout=attempt_timeout)
                except TimeoutError as exc:
                    timed_out = ChannelDeliveryError(
                        f"channel {channel!r} delivery timed out after {attempt_timeout:.1f}s "
                        f"of the ask's {window.budget}s budget (interaction {interaction_id})",
                        retryable=True,
                    )
                    attempts.failed(timed_out, timed_out=True)
                    raise timed_out from exc
                except Exception as exc:
                    attempts.failed(exc, timed_out=False)
                    raise
                attempts.returned()
        except BaseException as exc:
            if decided is not exc:
                # Raised outside the send span (the backoff sleep): decided here.
                retry_in = retry_delay(exc, attempt, window.deadline - loop.time(), interactions_settings())
            if retry_in is not None:
                # Intermediate failure: the question stays open for the next attempt —
                # never pruned here, never silent.
                logger.warning(
                    "channel %r delivery attempt %d/%d failed for interaction %s; retrying in %ss",
                    channel,
                    attempt,
                    interactions_settings().delivery_max_attempts,
                    interaction_id,
                    retry_in,
                    exc_info=exc,
                )
                continue
            raise
        return outcome


async def _prune_and_report_failure(
    store: InteractionStore,
    exc: BaseException,
    *,
    interaction_id: str,
    group: str,
    question: str,
    sensitive: bool,
    channel: str,
    recipient: str | None,
) -> bool:
    """Handle a delivery failure with no retry left: prune the question, then decide whether the caller must re-raise.

    Returns ``True`` when the failure is terminal
    (pruned, or a non-``Exception`` like cancellation — the caller re-raises loudly),
    ``False`` when a resolution beat the failure (``answered``/``gone`` — fall
    through to the answer wait). On a pruned cancellation the parked-question turn
    budget is marked; on a pruned genuine failure the abandonment event is stated.
    """
    result = await prune(store, interaction_id, group)
    if result == "pruned" or not isinstance(exc, Exception):
        # Pruned → nothing was answered; propagate the failure loudly. A non-Exception
        # (asyncio.CancelledError mid-send or mid-backoff, SystemExit) ALWAYS
        # propagates — cancellation is never retried and never swallowed.
        if isinstance(exc, asyncio.CancelledError):
            mark_parked_question(exc, interaction_id, question, sensitive)
        elif result == "pruned" and isinstance(exc, Exception):
            # Terminal delivery abandonment: state the fact as a best-effort platform
            # event that RIDES ALONGSIDE the raise — never a cancellation (handled
            # above), never the answered/gone fall-through, never a replacement for the
            # error path.
            await emit_delivery_failed(
                channel=channel,
                interaction_id=interaction_id,
                recipient=recipient,
                error=error_text(exc),
            )
        return True
    if result == "answered":
        logger.warning(
            "channel %r delivery failed for interaction %s after the question"
            " was already answered; falling through to the answer wait",
            channel,
            interaction_id,
            exc_info=exc,
        )
    else:
        logger.warning(
            "channel %r delivery failed for interaction %s but the question"
            " record was already gone; falling through to the answer wait",
            channel,
            interaction_id,
            exc_info=exc,
        )
    return False
