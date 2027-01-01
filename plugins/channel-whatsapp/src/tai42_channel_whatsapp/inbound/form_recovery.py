"""Recovery of a form answer the door refused.

The participant gets a fresh Flow for the same question, bounded by a cap; at the cap they are
told once that the answer was refused, and the ask times out.
"""

from __future__ import annotations

import logging

from tai42_contract.app import tai42_app
from tai42_contract.channels import AnswerForwardError, SendOutcome
from tai42_contract.conversations import AnswerPart, refused_answer_text

from tai42_channel_whatsapp.channel import send_form_ask_flow
from tai42_channel_whatsapp.channel.forms import (
    DOOR_REJECTION_MAX_CHARS,
    FLOW_BODY_MAX_CHARS,
    form_boolean_words,
    form_field_words,
)
from tai42_channel_whatsapp.client import send_message, send_outcome
from tai42_channel_whatsapp.connection import SendingNumber
from tai42_channel_whatsapp.conversation_texts import conversation_texts
from tai42_channel_whatsapp.correlation import PendingQuestion, bump_rejections, release_pending
from tai42_channel_whatsapp.flow_token import AskFormToken
from tai42_channel_whatsapp.flows_date_time import split_parts

logger = logging.getLogger("tai42_channel_whatsapp.inbound.forms")

# How many times a door-rejected form answer is recovered by re-sending a fresh
# Flow before the participant is told it could not be processed and the ask is left to
# time out.
_MAX_FORM_REJECTIONS = 5


def _door_error_line(retry_reason: str | None, retry_field: str | None, pending: PendingQuestion) -> str | None:
    """The door's own error line, the reason a refused form is re-sent or closed with.

    The door's OWN reason — the plain sentence for the refused field — led by that field's label
    (``"Label: sentence"``, the label the person saw on the field, read through the pending record's
    payload-label map) when the door names a declared field; the line is bounded at
    ``DOOR_REJECTION_MAX_CHARS`` (the ladder already bounds the reason; a line past the bound is
    never sent cut: the label is then left off, else the reason alone is re-capped). ``None`` when
    the door gave no reason.
    """
    if not retry_reason:
        return None
    labels = {key: label for label, key in (pending.form_names or {}).items()}
    drawn = split_parts(pending.schema).get(retry_field, (retry_field,))[0] if retry_field is not None else None
    label = labels.get(drawn) if drawn is not None else None
    if label is not None:
        line = f"{label}: {retry_reason}"
        if len(line) <= DOOR_REJECTION_MAX_CHARS:
            return line
    return retry_reason[:DOOR_REJECTION_MAX_CHARS]


async def recover_form_rejection(
    number: SendingNumber,
    wa_id: str,
    wamid: str,
    pending: PendingQuestion,
    retry_reason: str | None,
    retry_field: str | None = None,
) -> None:
    """Recover a door-rejected form answer by re-sending a fresh Flow for the SAME interaction.

    Bounded by ``_MAX_FORM_REJECTIONS``.

    The shared ladder returned RETRY_KEPT: it KEPT the reservation and — because this
    channel owns the retry notice — sent NO participant message, so the fresh Flow is the
    participant's single correction message (no double-messaging). ``retry_reason`` is the
    door's own (already-truncated) sentence and ``retry_field`` the field it refused. The reason
    is that sentence led by the field's label (``"Label: sentence"``, :func:`_door_error_line`), or,
    where the door gave none, the conversation's text for that; it fills the ``{reason}`` of the
    conversation's refusal. Ordering is
    load-bearing for Meta's redelivery:

    * Under the cap — re-send a fresh Flow (a token of the same ``interaction_id``,
      the SAME published Flow reproduced from the pending record's inputs, re-created if
      the cache was lost), then count the rejection on the STILL-HELD record. A re-send that
      itself fails leaves the counter unchanged and raises, releasing the wamid's claim — so
      Meta's redelivery re-runs the ladder, is refused again, and re-enters this path (the
      counter is spent only by a re-send that reached the participant).
    * At the cap — tell the participant once that the answer was refused and the question is closed;
      the ask times out on its side.
    """
    if pending.schema is None or pending.question is None:
        raise AnswerForwardError(
            f"cannot recover the form rejection for {wamid}: the pending record is missing its schema or question text"
        )
    interaction_id, schema = pending.correlation.interaction_id, pending.schema
    # Reproduce every per-send text from the stored wording catalogue: the form chapter's open
    # button, screen title, submit label and readback words so the re-sent Flow looks identical.
    wording = pending.correlation.wording
    form = wording.form if wording is not None else None
    texts = await conversation_texts(number.phone_number_id, wa_id)
    door_line = _door_error_line(retry_reason, retry_field, pending)
    if pending.rejections >= _MAX_FORM_REJECTIONS:
        logger.error(
            "form answer for %s rejected %d times (cap %d); not re-sending — telling the participant and "
            "letting the ask time out",
            wamid,
            pending.rejections,
            _MAX_FORM_REJECTIONS,
        )
        # Release the reservation the ladder kept: no re-Flow surface remains, so a
        # later inbound must bridge (not re-answer) while the ask times out server-side.
        await release_pending(number.phone_number_id, wa_id)
        final = refused_answer_text(texts, door_line, closed=True)

        async def send_final() -> SendOutcome:
            sent = await send_message(number, to=wa_id, body=final)
            return send_outcome(number, [sent])

        await tai42_app.conversations.send_recorded(
            channel="whatsapp",
            our_identity=number.phone_number_id,
            client_address=wa_id,
            content=AnswerPart(message=final),
            send=send_final,
        )
        return

    refusal = refused_answer_text(texts, door_line, closed=False)
    body_text = _rejection_body(pending.question, refusal)

    # A re-send that fails must NOT count the rejection:
    # the record is still held (the ladder kept it), so letting the error propagate is
    # enough — Meta's redelivery re-runs the ladder and re-enters this path. The one
    # sender reproduces the SAME Flow from the pending record's inputs (re-creating it if
    # the published-Flow cache was lost) and navigates to the entry screen with the same
    # prefill and options the first send carried.
    async def resend_flow() -> SendOutcome:
        sent = await send_form_ask_flow(
            number,
            to=wa_id,
            body_text=body_text,
            token=AskFormToken(number.phone_number_id, wa_id, interaction_id),
            schema=schema,
            pages=pending.form_pages,
            values=pending.form_values or {},
            options=pending.form_options or {},
            reactions=pending.form_reactions,
            open_label=form.open if form is not None else None,
            form_title=form.title if form is not None else None,
            form_submit=form.submit if form is not None else None,
            field_invalid=form_field_words(form, "invalid"),
            boolean_words=form_boolean_words(form),
        )
        return send_outcome(number, [sent])

    await tai42_app.conversations.send_recorded(
        channel="whatsapp",
        our_identity=number.phone_number_id,
        client_address=wa_id,
        content=AnswerPart(message=body_text),
        send=resend_flow,
    )
    await bump_rejections(number.phone_number_id, wa_id, pending)


def _rejection_body(question: str, tail: str) -> str:
    """The re-sent Flow's body: the question, then the refusal ``tail``.

    When the composed body would exceed ``FLOW_BODY_MAX_CHARS`` the question is
    dropped WHOLE — the fresh Flow re-presents the fields, so a mid-string ellipsis
    (forbidden by the no-silent-truncation posture) is never needed. ``tail`` is the
    conversation's refusal; its reason is bounded by :func:`_door_error_line` to
    ``DOOR_REJECTION_MAX_CHARS`` and its text is measured with that at deliver.
    """
    full = f"{question}\n\n{tail}"
    return full if len(full) <= FLOW_BODY_MAX_CHARS else tail
