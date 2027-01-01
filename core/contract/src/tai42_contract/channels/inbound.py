"""The shapes a channel hands a participant's inbound over with, and what the claim of a reply answers.

A reply is claimed through the ladder, as an answer or as an open form's reaction; an emoji a
participant puts on a message is a :class:`MessageReactionIn`.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, field_validator

from tai42_contract.entry_params import validate_entry_params


class InboundAnswerOutcome(StrEnum):
    """What the shared inbound-answer ladder decided for one inbound reply on a correlation key.

    A channel maps this to its own transport ack.
    """

    NO_CORRELATION = "no_correlation"  # no pending ask on this key — the CALLER bridges it as a normal turn
    FORWARDED = "forwarded"  # the answer was recorded; the correlation was released
    RETRY_KEPT = "retry_kept"  # the claim refused a re-answerable ask; correlation KEPT, participant re-prompted
    BRIDGED = "bridged"  # the ask has ended or the mismatch is hard; correlation released and the reply bridged
    # A ``bridge``-policy ask rejected a reply: the correlation is KEPT (the ask stays parked) and
    # the reply is bridged as a fresh turn with NO participant notice — the reply was a digression.
    BRIDGED_KEPT = "bridged_kept"


class AnswerClaimOutcome(StrEnum):
    """How the claim of one answer to a question ended."""

    ANSWERED = "answered"  # this answer was recorded
    ALREADY_ANSWERED = "already_answered"  # another answer had been recorded
    WITHDRAWN = "withdrawn"  # the question was withdrawn
    GONE = "gone"  # the question expired, or nothing is held of it
    REFUSED = "refused"  # the question stands; the answer does not fit it
    CLOSED = "closed"  # the form is still pending but no longer takes a submission
    CALLER_ASK = "caller_ask"  # the question is a run's to answer, never a channel's
    HANDLER_FAILED = "handler_failed"  # the question's submit check raised or missed its deadline


@dataclass(frozen=True, slots=True)
class AnswerClaim:
    """The result of claiming one answer.

    ``reason`` is the claim's own sentence, set on every outcome but ``ANSWERED``,
    ``ALREADY_ANSWERED`` and ``GONE``. The rest describe a ``REFUSED`` answer alone: ``field`` the
    dotted path of the one field that failed, when it is known; ``errors`` the submit check's
    message per field; ``retry_in_place`` whether the person may answer the same question again.
    """

    outcome: AnswerClaimOutcome
    reason: str | None = None
    field: str | None = None
    errors: dict[str, Any] | None = None
    retry_in_place: bool = True


@dataclass(frozen=True, slots=True)
class ReactionClaim:
    """The result of one reaction of an open form: exactly one of the four is set.

    ``update`` is the form update to apply; ``gone`` says the question is no longer an open
    reacting form; ``refused`` is the reason no update was made: the event or the values were
    malformed; ``failed`` is the whole sentence the person is told where the form's handler failed,
    never a reason to put into another.
    """

    update: dict[str, Any] | None = None
    gone: bool = False
    refused: str | None = None
    failed: str | None = None


class InboundBridge(BaseModel):
    """The context a bridged turn needs when a reply is not (or no longer) an answer.

    A channel hands one of these to :meth:`AppChannels.handle_inbound_answer` alongside
    the correlation key and answer value. ``channel_id`` is the registered channel
    name; ``our_identity`` and ``client_address`` are the conversation's two addresses
    (the operator identity the turn answers from, and the participant's attested address /
    thread); ``cap_key`` is the party the per-address turn cap holds accountable;
    ``provider_message_id`` dedupes a provider redelivery at the conversation seam;
    ``medium_message_id`` is the id the medium gives the message itself, the one a later
    quote names (``None`` only when the medium has no such id);
    ``reply_to_medium_message_id`` is the medium's id of the message this reply quotes (``None``
    when it quotes none); both arms carry it, so the asker or the bridged turn reads the quote;
    ``bridge_text`` is the channel's faithful rendering of the participant's message for a
    bridged turn.

    ``owns_retry_notice`` lets a channel OWN the participant-facing correction message on a
    retryable rejection. The default (False) is that the ladder sends the generic
    "that didn't match, try again" notice on :attr:`InboundAnswerOutcome.RETRY_KEPT`.
    When True, the channel's correction surface IS a re-ask the channel renders off
    RETRY_KEPT (a re-opened WhatsApp Flow, a Slack modal's inline Block-Kit error), so
    the ladder SKIPS its notice to avoid double-messaging — it still keeps the
    correlation and still emits the operator event (tagged ``notice_owner="channel"``).
    It applies ONLY to the retryable path: on a hard mismatch (a closed ask) the
    channel's re-ask surface is moot, so the ladder always sends the final "question is
    closed" notice regardless of this flag.

    ``params`` is the OPTIONAL opaque channel enrichment this inbound reply carries — the
    ANSWER-path counterpart of a conversation entry's ``params``: a tapped reply id, a template
    button payload, a referral. The ladder threads it BOTH
    ways with the same seam symmetry — claimed with the answer
    (landing on :class:`~tai42_contract.interactions.models.InteractionResponse.params`, read by
    the asking run beside ``answer``) AND, when the reply is instead BRIDGED as a fresh turn,
    passed to ``accept`` as its ``params`` — so enrichment is never dropped on either arm. The
    SAME transport vocabulary (:func:`~tai42_contract.entry_params.validate_entry_params`) bounds
    it; the platform attaches no meaning and NO TRUST. ``None`` means no enrichment.

    ``locale`` is the language hint of the message, as
    :meth:`~tai42_contract.app.facets.AppConversations.accept` takes it: a refusal of the answer is
    told by it, and a bridged turn enters with it.
    """

    model_config = ConfigDict(frozen=True)

    channel_id: str
    our_identity: str
    client_address: str
    cap_key: str
    provider_message_id: str
    medium_message_id: str | None
    reply_to_medium_message_id: str | None
    bridge_text: str
    owns_retry_notice: bool = False
    params: dict[str, str] | None = None
    locale: str | None = None

    @field_validator("params")
    @classmethod
    def _check_params(cls, value: dict[str, str] | None) -> dict[str, str] | None:
        if value is None:
            return None
        return validate_entry_params(value)


class MessageReactionIn(BaseModel):
    """A participant's emoji on a message, or its removal, as the channel received it.

    ``event_id`` is the channel's id of the reaction itself. ``emoji`` is the channel's value
    unchanged, ``None`` where a removal names none. ``removed`` says the emoji was taken off.
    ``participant`` is the channel's id of the person who reacted, ``None`` where the medium names
    none. ``medium_message_id`` is the medium's id of the message reacted to.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    event_id: str
    emoji: str | None
    removed: bool
    participant: str | None
    medium_message_id: str

    @field_validator("event_id", "emoji", "participant", "medium_message_id")
    @classmethod
    def _non_blank(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("must be non-blank")
        return value


class InboundAnswerResult(BaseModel):
    """The result of one inbound-answer ladder run.

    ``outcome`` is the ladder's decision. ``retry_reason`` and ``retry_field`` carry the
    claim's OWN (already length-bounded) refusal message and the failing field name so a
    channel that OWNS its correction surface (a re-opened WhatsApp Flow, a Slack modal's
    inline Block-Kit error) can render the claim's SPECIFIC message rather than a generic
    line. Both are populated when the claim refused the answer's content — on
    :attr:`InboundAnswerOutcome.RETRY_KEPT` (either ``notice_owner`` variant) and on a
    hard-mismatch :attr:`InboundAnswerOutcome.BRIDGED` — and are ``None`` on every other
    outcome (no correlation, a recorded answer, the bridge of an ended ask). The sentence a
    person reads is :func:`~tai42_contract.conversations.refused_answer_text`'s. A channel that
    renders no correction of its own simply ignores them and maps ``outcome``.
    """

    model_config = ConfigDict(frozen=True)

    outcome: InboundAnswerOutcome
    retry_reason: str | None = None
    retry_field: str | None = None
