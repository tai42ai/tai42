"""The pending question a visitor's answer or reaction may go to: their own, and one this plugin forwards.

Both question doors read it before they act, so a foreign question, an unknown one and one completed at its
own page answer the same not-found, and nothing is consumed.
"""

from __future__ import annotations

from dataclasses import dataclass

from tai42_channel_web.routes.session_access import _serves
from tai42_channel_web.store.questions import QuestionRecord, peek_question
from tai42_channel_web.store.registrations import SessionRegistration

QUESTION_NOT_FOUND = "question not found (unknown, expired, or already answered)"


@dataclass(frozen=True)
class ForwardableQuestion:
    """A pending question the visitor owns, and the callback door its answer or reaction is forwarded to."""

    record: QuestionRecord
    callback_url: str


async def peek_forwardable_question(
    registration: SessionRegistration, interaction_id: str
) -> ForwardableQuestion | None:
    """The pending question ``interaction_id`` READ for this visitor, never claimed; ``None`` where they may not act.

    A record is the visitor's only when BOTH its web route identity and its address are theirs, so a foreign
    question is never revealed as existing; a record with no forward target was completed at its own page.
    """
    pending = await peek_question(interaction_id)
    if (
        pending is None
        or pending.callback_url is None
        or not _serves(registration, pending.identity)
        or pending.address != registration.visitor_id
    ):
        return None
    return ForwardableQuestion(record=pending, callback_url=pending.callback_url)
