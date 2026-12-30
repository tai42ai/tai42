"""The internal turn-outcome value types and their constructors.

A turn resolves to exactly one of a silent no-reply, an answered reply, a failure, or a
yield to a newer turn; these are the shapes plus the helpers that build an answer part, the
client-safe error text and the line a failed turn delivers.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from tai42_contract.conversations import (
    AnswerPart,
    ConversationRoute,
    InboundRejectionReason,
    ReplyTexts,
    joined_answer_text,
)
from tai42_contract.interactions import RunTerminalFailed

from tai42_skeleton.conversations.models import TurnFailureKind
from tai42_skeleton.interactions.terminal_failure import failed_outcome_detail

# Client-safe text for a failed turn; the internal detail goes to the record's ``error``.
_ERROR_ANSWER_TEXT = "Sorry, something went wrong handling your message. Please try again."

# The built-in text of a message refused for the state of its session, its route or its route's key, or dropped.
_UNAVAILABLE_TEXT = "This line is not available right now."

# The one fixed participant notice per inbound rejection reason. Generic and domain-neutral: the
# notice states the fact without echoing the participant's content, and the specific kind
# refused rides the operator event, never the reply text.
REJECTION_NOTICES: dict[InboundRejectionReason, str] = {
    InboundRejectionReason.UNSUPPORTED_TYPE: "This content type is not supported here.",
    InboundRejectionReason.TOO_LARGE: "That file is too large to accept here.",
    InboundRejectionReason.COULD_NOT_RECEIVE: "That attachment could not be received.",
    InboundRejectionReason.UNREADABLE: "That message could not be read. Please send it again.",
    InboundRejectionReason.CHOICE_UNAVAILABLE: (
        "That choice is no longer available. Please type your reply as a message."
    ),
}

#: The catalogue member of the platform's line a failed turn owes a participant who sent it.
OwedLine = Literal["error", "unavailable", "rejected_unsupported_type"]

_OWED_LINE_DEFAULTS: dict[OwedLine, str] = {
    "error": _ERROR_ANSWER_TEXT,
    "unavailable": _UNAVAILABLE_TEXT,
    "rejected_unsupported_type": REJECTION_NOTICES[InboundRejectionReason.UNSUPPORTED_TYPE],
}


@dataclass(frozen=True)
class _SilentOutcome:
    """A turn that produced no reply — a designed no-reply, never an error.

    On the channel door nothing is ever sent (terminal ``silent``); on the api door an explicit
    silent marker is delivered through the durable machine.

    ``reply_pending`` is ``True`` for a turn whose reply is a later record, not this one: a tool turn
    that went silent because its visit left the target parked (the run's later answer), and a message
    a session took as its input (the session's replies in its turn on it). ``note`` is the internal
    detail recorded, never delivered, of a message a session took as its input.
    """

    reply_pending: bool = False
    note: str | None = None


@dataclass(frozen=True)
class _ResolvedOutcome:
    """A turn that produced an ``answered`` reply to deliver.

    ``parts`` is the ORDERED, non-empty list of rich :class:`AnswerPart` messages the turn
    produced — one for a single-message answer, several for an ordered multi-message one (a tool
    route emitting an array of strings and/or part objects). ``answer`` is the part MESSAGE texts
    joined with a blank line — the whole-text form every plain-text reader consumes.
    ``reply_pending`` is ``True`` where the parts are a greeting alone and the turn's reply is still
    a later record's.
    """

    parts: list[AnswerPart]
    reply_pending: bool = False

    @property
    def answer(self) -> str:
        """The part messages as one joined string.

        What intake dedup, transcripts and the api door body read, and equal to the single part's
        text for one part. A media-only part contributes nothing, so an all-media
        outcome joins to ``""``.
        """
        return joined_answer_text(self.parts)


@dataclass(frozen=True, slots=True)
class _FailedOutcome:
    """A turn that ended failed.

    ``error`` is the internal detail kept on the record and in the logs; ``reply`` is the target's
    own participant-facing text (``RunTerminalFailed.reply``), ``None`` when the target gave none.
    ``owed`` is the catalogue member of the platform's line owed when the target gave none.
    ``leading_parts`` are messages delivered ahead of the failure line (an owed first-contact
    greeting). ``failure_kind`` is what the maker of the failure knows of it. What, if anything, the
    participant reads is resolved by :func:`failure_line` against the route and who sent the turn, never here.
    """

    error: str
    reply: str | None
    owed: OwedLine = "error"
    failure_kind: TurnFailureKind = "other"
    leading_parts: tuple[AnswerPart, ...] = ()


@dataclass(frozen=True)
class _SupersededOutcome:
    """A turn that yielded to a newer message — resolve it ``superseded``, no reply, no delivery.

    Produced when a target raises :class:`~tai42_contract.conversations.TurnSupersededError` (a
    tool that read the pending seam and stopped before an irreversible step); the platform's
    cancel watcher takes the same outcome by a different path (``overlap.supersede_lead``).
    ``successor_id`` is the ``message_id`` of the turn that took this one's place.
    """

    successor_id: str


#: A tool turn resolves to exactly one of these shapes — no coercible in-between.
_ToolOutcome = _SilentOutcome | _ResolvedOutcome | _FailedOutcome | _SupersededOutcome


def _text_part(text: str) -> AnswerPart:
    """A plain text-only :class:`AnswerPart`.

    The shape the platform's own replies (agent answers, tool string replies, greetings,
    error/slow-down text, pairing replies) take.
    """
    return AnswerPart(message=text)


def reply_text(route: ConversationRoute | None, member: str, default: str, locales: tuple[str, ...]) -> str:
    """The participant-facing text of one of the platform's fixed replies on ``route``.

    The route's ``reply_texts`` member named ``member`` in the first of the conversation's languages
    ``locales`` it holds, else ``default`` (the built-in English). ``member`` must name a
    :class:`~tai42_contract.conversations.ReplyTexts` member: an unknown name raises
    :class:`KeyError`, so a misspelt member is a loud bug, never a silent default.
    """
    if member not in ReplyTexts.model_fields:
        raise KeyError(member)
    texts = route.reply_texts if route is not None else None
    value = texts.text(member, locales) if texts is not None else None
    return value if value is not None else default


def owed_line_text(route: ConversationRoute | None, owed: OwedLine, locales: tuple[str, ...]) -> str:
    """The text of the platform's line ``owed`` on ``route``: the route's member, else the built-in English."""
    return reply_text(route, owed, _OWED_LINE_DEFAULTS[owed], locales)


def _error_answer_text(route: ConversationRoute | None, locales: tuple[str, ...]) -> str:
    """The platform's fixed participant-facing text for a failed turn.

    The route's ``reply_texts.error`` when it holds one of ``locales``, else the built-in English default. A
    ``None`` route (no route in scope) falls back to the default. Only the participant-facing
    ``answer`` resolves through the route — the record's ``error`` detail and the logs keep the
    built-in wording.
    """
    return owed_line_text(route, "error", locales)


def failure_line(
    route: ConversationRoute | None, outcome: _FailedOutcome, *, participant_sent: bool, locales: tuple[str, ...]
) -> str | None:
    """The text a failed turn delivers to the participant, ``None`` when nothing is delivered.

    The target's own ``reply`` is always delivered: a consumer that speaks on failure is heard
    whoever sent the turn. The platform's line of the outcome's ``owed`` member is owed only to a
    turn the participant sent (``participant_sent``); any other that fails with no reply is answered
    with nothing, and the failure stays on the record and in the logs.
    """
    if outcome.reply is not None:
        return outcome.reply
    if participant_sent:
        return owed_line_text(route, outcome.owed, locales)
    return None


def _tool_error(detail: str, *, failure_kind: TurnFailureKind = "other") -> _FailedOutcome:
    return _FailedOutcome(error=detail, reply=None, failure_kind=failure_kind)


def _terminal_failure(exc: RunTerminalFailed) -> _FailedOutcome:
    """The failed outcome of a turn whose target RAISED a terminal failure.

    It carries the target's ``reply``; the ``error`` detail is the opaque outcome rendered whole by
    :func:`failed_outcome_detail`, never read key by key.
    """
    return _FailedOutcome(error=failed_outcome_detail(exc.outcome), reply=exc.reply, failure_kind="run_failed")


def _pairing_reply(text: str) -> _ResolvedOutcome:
    return _ResolvedOutcome(parts=[_text_part(text)])
