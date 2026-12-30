"""Correlated-answer ladder and the conversation bridge.

A reply that matches a pending question is resolved through the ONE shared
inbound-answer ladder; a message with no route, or a correlation miss, enters the
conversation bridge as a fresh turn.
"""

from __future__ import annotations

import logging
from typing import Any

from tai42_contract.app import tai42_app
from tai42_contract.channels import (
    InboundAnswerOutcome,
    InboundBridge,
)
from tai42_contract.interactions.models import LocationElement, MediaItem
from tai42_kit.conversations.entry_params import OverBoundParamsMode, bound_entry_params
from tai42_kit.interactions import entered_form

from tai42_channel_whatsapp.channel_door import CHANNEL_DOOR_NAME
from tai42_channel_whatsapp.connection import SendingNumber
from tai42_channel_whatsapp.correlation import (
    PendingQuestion,
    correlation_key,
    whatsapp_correlation_store,
)
from tai42_channel_whatsapp.flows_date_time import joined_schema

logger = logging.getLogger(__name__)


def _render_answer_for_bridge(answer: str | dict[str, Any], pending: PendingQuestion) -> str:
    """A faithful, ALWAYS non-empty text rendering of a correlated reply for the conversation bridge.

    Used when the interaction is terminally gone. A typed reply or a resolved
    select tap is already its human-readable string; a
    completed Flow form renders through :func:`~tai42_kit.interactions.entered_form` against the
    pending ask's schema.
    """
    if isinstance(answer, str):
        return answer
    # Each date and time was joined in the zone its schema carries; no clock time is left to read.
    return entered_form(answer, joined_schema(pending.schema), None).text


async def resolve_answer(
    number: SendingNumber,
    wa_id: str,
    wamid: str,
    answer: str | dict[str, Any],
    pending: PendingQuestion,
    params: dict[str, str] | None = None,
    *,
    reply_to_medium_message_id: str | None,
) -> None:
    """Resolve a correlated reply against its pending ask via the ONE shared ladder.

    ``answer`` is already final: a typed reply's stripped body, the option text an
    interactive tap resolved to, or the coerced dict of a completed form (Flow).
    ``reply_to_medium_message_id`` is the ``wamid`` the reply quotes (its ``context.id``).
    ``params`` are the reply's entry-params, carried beside the answer or on the turn the reply
    is bridged as; a set over a bound is dropped whole (logged and counted) and the answer goes
    without it. The ladder claims the answer, releases or keeps the pending ask in the plugin's
    :class:`CorrelationStore`, and returns the outcome the channel maps:

    * ``NO_CORRELATION`` — the ask expired between the channel's decode-peek and the
      ladder's own peek: bridge the reply as a fresh turn (never lost).
    * ``RETRY_KEPT`` on a FORM ask — the channel owns the correction surface
      (``owns_retry_notice=True``, so the ladder sent NO participant notice): re-send a fresh
      Flow carrying the claim's own reason so the participant can answer again in place.
    * ``FORWARDED`` (the answer was recorded), ``BRIDGED`` (the ask takes no answer any more, one
      another answer closed included: the ladder bridged the reply), ``BRIDGED_KEPT`` (the reply
      was bridged and the ask stays open) or ``RETRY_KEPT`` on a text/select ask (the ladder sent
      the generic notice) — nothing more to do.

    A failure of the ladder (:class:`AnswerForwardError`: the question's submit check failed; a
    store fault) propagates so Meta redelivers and re-runs it; the raise releases the wamid's claim.
    """
    # Deferred import: ``forms`` depends on this module (the ladder + bridge), so the
    # form-recovery back-edge is imported here to keep the package import graph acyclic.
    from tai42_channel_whatsapp.inbound.forms import recover_form_rejection

    params = bound_entry_params(params, mode=OverBoundParamsMode.DROP, door=CHANNEL_DOOR_NAME)
    is_form = pending.schema is not None
    bridge_text = _render_answer_for_bridge(answer, pending)
    result = await tai42_app.channels.handle_inbound_answer(
        channel_id="whatsapp",
        correlation_key=correlation_key(number.phone_number_id, wa_id),
        answer=answer,
        store=whatsapp_correlation_store,
        bridge=InboundBridge(
            channel_id="whatsapp",
            our_identity=number.phone_number_id,
            client_address=wa_id,
            # The provider attests the wa_id, so it is both the conversation identity
            # and the party the turn cap holds accountable.
            cap_key=wa_id,
            provider_message_id=wamid,
            # The wamid is also the id a quoting reply's ``context.id`` names.
            medium_message_id=wamid,
            reply_to_medium_message_id=reply_to_medium_message_id,
            bridge_text=bridge_text,
            # A form ask's correction surface is a re-opened Flow the channel renders
            # off RETRY_KEPT; a text/select ask is re-answered in place, so core owns
            # its notice. Setting this per ask-shape keeps the participant messaged exactly
            # once either way.
            owns_retry_notice=is_form,
            params=params,
        ),
    )
    if result.outcome is InboundAnswerOutcome.NO_CORRELATION:
        await bridge_inbound(
            number.phone_number_id,
            wa_id,
            bridge_text,
            wamid,
            params=params,
            reply_to_medium_message_id=reply_to_medium_message_id,
        )
        return
    if result.outcome is InboundAnswerOutcome.RETRY_KEPT and is_form:
        await recover_form_rejection(number, wa_id, wamid, pending, result.retry_reason, result.retry_field)


async def bridge_inbound(
    phone_number_id: str,
    wa_id: str,
    text: str,
    wamid: str,
    form: dict[str, Any] | None = None,
    params: dict[str, str] | None = None,
    attachments: list[MediaItem] | None = None,
    location: LocationElement | None = None,
    form_tag: str | None = None,
    *,
    reply_to_medium_message_id: str | None,
) -> None:
    """Route an uncorrelated inbound message into the conversation bridge.

    ``our_identity`` = phone_number_id, ``client_address`` = wa_id (verbatim);
    ``form`` is a submitted form's structured copy (an ask-less form, or a completed Flow
    that answers no pending ask), riding beside its rendered ``text``; ``form_tag`` is the
    caller-set opaque per-send tag the notify-form token carried back, handed to the bridge
    beside ``form`` (the platform bounds it, never interprets it); ``params`` are the
    channel's opaque entry-params (reply ids, referral, media identity — see the ``params``
    vocabulary block) forwarded verbatim to the tool target's payload;
    ``reply_to_medium_message_id`` is the ``wamid`` the message quotes (``None`` when it
    quotes none), which the platform resolves into the quoted text.
    ``attachments`` (typed participant media) and
    ``location`` (a shared geographic point) are the structured inbound content that lands on
    a tool target's payload under the stable ``attachments``/``location`` keys; inbound media
    passes the served :class:`MediaItem` it was ingested to (see the INBOUND MEDIA note in
    ``rich_content``), and an inbound location passes its typed :class:`LocationElement`.
    ``text`` is non-blank: every caller has read it from the message first. A message with no
    route bound is logged and skipped; a retryable overflow or infrastructure failure
    propagates as a 5xx so Meta redelivers.

    ``params`` are bounded HERE before accept: a bound violation (which would otherwise 5xx and
    have Meta redeliver the same poison message forever) drops the whole params set (logged and
    counted, naming the bound/key, never an opaque value) and bridges the turn without it — the
    participant's message is never lost to a params bound.
    """
    params = bound_entry_params(params, mode=OverBoundParamsMode.DROP, door=CHANNEL_DOOR_NAME)
    try:
        await tai42_app.conversations.accept(
            channel="whatsapp",
            our_identity=phone_number_id,
            client_address=wa_id,
            # The provider attests the wa_id, so it is both the conversation identity and
            # the party the turn cap holds accountable.
            cap_key=wa_id,
            text=text,
            provider_message_id=wamid,
            medium_message_id=wamid,
            reply_to_medium_message_id=reply_to_medium_message_id,
            params=params,
            form=form,
            attachments=attachments,
            location=location,
            form_tag=form_tag,
        )
    except LookupError as exc:
        logger.warning("unrouted whatsapp inbound %s dropped: %s", wamid, exc)
