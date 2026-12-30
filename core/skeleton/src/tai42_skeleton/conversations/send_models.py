"""What a record keeps of its sends: the messages sent, the question an ask carried and the reply it took."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from tai42_contract.conversations import ReplyTo

#: The path a send record's message took: ``notify`` is ``notify_user``, ``ask`` an
#: interaction's question, ``notice`` a platform notice to the participant, ``channel`` a
#: channel plugin's own send.
SentBy = Literal["notify", "ask", "notice", "channel"]


class SentMessage(BaseModel):
    """One sent part of a record's answer and the provider ids its medium gave it.

    ``part`` indexes the record's ``answer_parts`` (``0`` for a plain-text answer), ``chars``
    is how much of that part this message carried, and ``provider_message_ids`` are the ids an
    out-of-band receipt correlates.
    """

    model_config = ConfigDict(frozen=True)

    part: int = Field(ge=0)
    chars: int = Field(ge=0)
    provider_message_ids: list[str]


class AskSend(BaseModel):
    """The question an ``ask`` send record carries out, and how its delivery attempts went.

    ``sensitive`` is the question's own flag: a reply to it is recorded without its body.
    ``attempts`` counts the delivery attempts that ran; ``timed_out_attempts`` numbers the ones
    that passed their bound with no answer from the medium, each of which may have reached the
    participant. Both are written when the send ends and are ``None`` until then, so they stay
    ``None`` on a record whose send was stranded: how many attempts ran is not known.
    """

    model_config = ConfigDict(frozen=True)

    interaction_id: str = Field(min_length=1)
    answer_format: str
    sensitive: bool
    attempts: int | None = Field(default=None, ge=0)
    timed_out_attempts: list[int] | None = None


class AskReply(BaseModel):
    """The participant's reply to an ask, as it came over the channel.

    ``answer`` is ``None`` on a sensitive ask: the record keeps that a reply came, when, and its
    ``medium_message_id``, never its body. ``reply_to`` is the earlier message the reply quoted, as
    resolved when the reply was recorded, ``None`` when it quoted none; it is kept on a sensitive
    ask too, since it is about another message.
    """

    model_config = ConfigDict(frozen=True)

    answer: Any | None = None
    medium_message_id: str | None = None
    answered_at: datetime
    reply_to: ReplyTo | None = None


class AskSendView(BaseModel):
    """A record's :class:`AskSend` as a read door serves it.

    The route owner's whole read carries every field, ``attempts`` and ``timed_out_attempts`` as
    ``null`` while the attempts are not known; the caller projection carries only ``sensitive``,
    so the others are absent from it.
    """

    sensitive: bool
    interaction_id: str | None = Field(default=None, min_length=1)
    answer_format: str | None = None
    attempts: int | None = Field(default=None, ge=0)
    timed_out_attempts: list[int] | None = None


class AskReplyView(BaseModel):
    """A record's :class:`AskReply` as a read door serves it.

    ``answer`` is ``None`` on a sensitive ask. The route owner's whole read carries every field;
    the caller projection carries only ``answer`` and ``reply_to``, so the others are absent from it.
    """

    answer: Any | None
    medium_message_id: str | None = None
    answered_at: datetime | None = None
    reply_to: ReplyTo | None = None
