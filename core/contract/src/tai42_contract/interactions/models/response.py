"""The ``ask`` answer and interaction-state models.

``InteractionResponse`` is the validated answer pushed onto the reply channel;
``AskAnswer`` is the one value a synchronous asker receives;
``InteractionState`` is the mutable record the answer endpoint reads;
``SuspendedInteraction`` is the sentinel an ``async`` ask returns in place of an answer.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from tai42_contract.entry_params import validate_entry_params
from tai42_contract.interactions.models.request import InteractionRequest
from tai42_contract.interactions.reply_text import ReplyText
from tai42_contract.reply_to import ReplyTo

#: The MCP ``_meta`` key under which the platform's elicitation bridge hands an elicitation asker
#: the message the answering reply quoted: ``ReplyTo.model_dump(mode="json")``, or ``null`` when the
#: reply quoted none or the answer did not come over a channel. The bridge asks an elicitation with no
#: channel, so it is answered in the inbox and the key reads ``null`` there. Parsed back with
#: :meth:`~tai42_contract.conversations.ReplyTo.model_validate`.
ELICIT_META_REPLY_TO: Final = "tai42/reply_to"


class InteractionResponse(BaseModel):
    """The answer. Validated server-side before it wakes the caller.

    ``params`` is the OPTIONAL opaque channel enrichment carried WITH the answer — the answer-path
    counterpart of the bridge path's :class:`~tai42_contract.channels.InboundBridge.params` and a
    conversation entry's ``params``: when a tap/reply that ANSWERS a pending ask also carries
    channel-specific context (a tapped reply id, a template button payload, a referral) the
    channel encodes it as string entries here. The SAME transport vocabulary
    (:func:`~tai42_contract.entry_params.validate_entry_params`) bounds it as every params seam;
    the platform attaches no meaning and NO TRUST. ``None`` means no enrichment — a plain answer.
    The asker receives it as is, beside ``answer``, in the :class:`AskAnswer` a synchronous ask
    returns and, as JSON, in a continuation's ``ask_result`` (as a preset's output stage maps it,
    when the park sits under one).

    ``medium_message_id`` is the id the medium gave the participant's reply message, the one a
    later quote names; ``None`` when the answer did not arrive as a message on a medium (an
    operator or caller answer) or the medium has no such id.

    ``reply_to_medium_message_id`` is the medium's id of the message the answering reply quoted;
    ``None`` when it quoted none or the answer did not arrive over a channel. It holds the id only,
    never the quoted text: the platform resolves the text from the conversation record and hands
    it to the asker as ``reply_to``, beside ``answer``.
    """

    interaction_id: str
    answer: Any
    answered_by: str
    answered_at: datetime
    params: dict[str, str] | None = None
    medium_message_id: str | None = None
    reply_to_medium_message_id: str | None = None

    @field_validator("params")
    @classmethod
    def _check_params(cls, value: dict[str, str] | None) -> dict[str, str] | None:
        if value is None:
            return None
        return validate_entry_params(value)


class AskAnswer(BaseModel):
    """The one value a synchronous asker receives: the answer, the message it quoted, and its params.

    A parked ask's continuation is handed the same value as JSON, its ``ask_result``; on expiry its
    ``answer`` is the expiry marker and ``reply_to`` and ``params`` are ``None``.

    ``answer`` is the answer value exactly as the answering party gave it; on a sensitive ask it is
    the :class:`~tai42_contract.secrets.SecretValue` wrapping it, held by reference, so dumping this
    value to JSON refuses loudly as a dump of the bare ``SecretValue`` does. The answer is never
    changed or merged with the quote or the params.

    ``reply_to`` is the message the answering reply quoted, as the platform resolved it from the
    conversation record; ``None`` when the reply quoted none or the answer did not come over a
    channel. ``params`` is the channel's opaque enrichment of the answering tap or reply
    (:attr:`InteractionResponse.params`, the same vocabulary, no platform meaning), passed through
    as is; ``None`` when the answer carried none. Frozen.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    answer: Any
    reply_to: ReplyTo | None
    params: dict[str, str] | None

    @field_validator("params")
    @classmethod
    def _check_params(cls, value: dict[str, str] | None) -> dict[str, str] | None:
        if value is None:
            return None
        return validate_entry_params(value)


class InteractionState(BaseModel):
    """Mutable companion to the immutable stream entry, keyed by interaction id.

    A ``withdrawn`` ask was closed unanswered by what it waited on; ``withdrawn_cause`` names
    that end, and is set exactly when the status is ``withdrawn``.
    """

    status: Literal["pending", "answered", "withdrawn"]
    group_id: str
    request: InteractionRequest
    response: InteractionResponse | None = None
    withdrawn_cause: str | None = None

    @model_validator(mode="after")
    def _check_withdrawn_cause(self) -> InteractionState:
        if (self.status == "withdrawn") != (self.withdrawn_cause is not None):
            raise ValueError("withdrawn_cause is set exactly when the status is withdrawn")
        return self


def _utc_deadline(value: datetime | None) -> datetime | None:
    """A park's deadline in UTC; a naive one, which no aware ``now()`` can be compared with, is refused."""
    if value is None:
        return None
    if value.tzinfo is None:
        raise ValueError("datetime must be timezone-aware (UTC)")
    return value.astimezone(UTC)


class SuspendedInteraction(BaseModel):
    """The sentinel an ``async`` ask returns in place of an answer.

    Any async-suspending tool returns it to signal the caller was parked, keyed by
    ``interaction_id`` so the resume path can find the parked question. Generic:
    a resuming driver's resume state is keyed by this id, not carried here.
    """

    interaction_id: str
    # The park's deadline. For one ask, that ask's deadline; a driver that surfaces a whole
    # step reports the LATEST of its open asks' deadlines — the moment past which nothing
    # of the step remains open — so a caller that parks on the step, releases it, or sizes any
    # wait for it bounds that wait by this value, the same rule the step's own barrier is sized
    # by. ``None`` when no open ask carries a deadline.
    expiry_at: datetime | None = None
    # The resume continuation this park was raised UNDER — the one driver entitled to ADOPT
    # it as its own park (see ``tai42_kit.interactions.park_adoption.assert_park_adoptable``). A
    # park has exactly one resume owner, so a caller that turns a returned sentinel into its own
    # park state must be that owner.
    # An ask that parks always stamps it, so ``None`` means the sentinel was NOT minted by an
    # ask: a nested RUN's park surfaced at its tool face, which no caller may adopt.
    resume_owner: str | None = None
    # Every ask this park represents. For a single ask it is ``[interaction_id]`` (filled by
    # default); a driver that surfaces a whole step at one tool face MERGES the
    # per-ask sentinels' lists here.
    interaction_ids: list[str] = Field(default_factory=list)
    # The asks addressed to the CALLER (``to="caller"``), a nested run's among them, which
    # ``interaction_ids`` may not name. Empty for a park of only user asks; a driver merges the
    # per-ask lists when it surfaces a step.
    caller_interaction_ids: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _default_interaction_ids(self) -> SuspendedInteraction:
        # A sentinel always represents at least its own ask, so an unset ``interaction_ids``
        # defaults to the single id; ``caller_interaction_ids`` stays as given.
        if not self.interaction_ids:
            self.interaction_ids = [self.interaction_id]
        return self

    @field_validator("expiry_at")
    @classmethod
    def _ensure_expiry_tz_aware(cls, value: datetime | None) -> datetime | None:
        return _utc_deadline(value)


class ResumeBuffered(BaseModel):
    """A resume that did NOT drive its run to a terminal: questions the run waits on are still open.

    A held run can wait on SEVERAL asks at once, its own and those of the runs nested in it.
    Answering one of them buffers that answer and leaves the run suspended until the last resolves. A
    resuming driver returns this in place of a terminal to say exactly that: ``remaining_ids`` are the
    questions the waiting run still has open. It is NOT terminal — the platform's delivery chokepoint
    delivers nothing for it (the run stays parked), and ``visit`` normalises it to the caller/user
    partition of the remaining ids. Kept by TYPE through the run-tool seam alongside
    ``SuspendedInteraction`` so a caller recognises a still-suspended run rather than mistaking it
    for a terminal result.

    A run nested in the waiting run asks its own questions, so the driver names those too, and reports
    the owner and the deadline of the waiting step beside them. Both facts stay in process: the wire
    marker carries ``remaining_ids`` alone.

    No remaining id means the run still waits, till ``expiry_at``, with nothing to answer now: a run it
    waits for is driven on, whose end or next questions are on their way. A resume that has no end to
    deliver is a :class:`ResumeHandedOff`.

    ``resume_owner`` is the resume continuation the waiting step is resumed under; ``None`` means the
    driver names none, and the continuation the open asks store stands.

    ``expiry_at`` is the latest deadline among ``remaining_ids``, the step's own where there are none,
    ``None`` when the driver reports none.
    """

    remaining_ids: list[str] = Field(default_factory=list)
    resume_owner: str | None = None
    expiry_at: datetime | None = None

    @field_validator("expiry_at")
    @classmethod
    def _ensure_expiry_tz_aware(cls, value: datetime | None) -> datetime | None:
        return _utc_deadline(value)


class ResumeHandedOff(BaseModel):
    """A resume that has no end to deliver, and nothing to wait on either.

    Another worker drives the run on and delivers its end, or the caller that waited for the end took it,
    or the driver gave up on the delivery this resume was made for. The platform's delivery chokepoint
    delivers nothing for it, and turns away a caller that waits for the outcome. Kept by TYPE as
    :class:`ResumeBuffered` is, so it is never read as a terminal result.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)


#: What a run hands back in place of its end, kept by TYPE through the run-tool seam: it parked, it still waits on
#: other questions, or its end is another's to deliver.
ParkSignal = SuspendedInteraction | ResumeBuffered | ResumeHandedOff


class RunFailed(BaseModel):
    """A run's failed terminal returned across a chain fire; ``outcome`` is the failing driver's opaque mapping.

    A driver that resumes another driver's run through a chain-delivery tool reads the failure by
    TYPE, never by a status word inside the outcome: the outcome stays the failing driver's own
    JSON mapping, carried whole. A continuation face raises
    :class:`~tai42_contract.interactions.RunTerminalFailed` with it, so the platform delivers FAILED.

    ``reply`` is the optional participant-facing text a conversation door shows in place of its
    fixed failure line, under the same rules as :class:`~tai42_contract.interactions.RunTerminalFailed`'s
    ``reply``: the platform never inspects or changes it, and the target that sets it owns that it
    is safe for the participant. ``None`` means no reply.

    ``run_delivery_id`` names the run that failed, whose id the failure is delivered under; ``None`` is the run
    whose question was answered, as in :class:`~tai42_contract.interactions.RunEnd`.
    """

    model_config = ConfigDict(frozen=True)

    outcome: dict[str, Any]
    reply: ReplyText | None = None
    run_delivery_id: str | None = None
