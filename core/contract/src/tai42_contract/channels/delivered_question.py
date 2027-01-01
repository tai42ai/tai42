"""What a question's delivery and the end of it both carry: the question, whom it went to, and its deadline."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated

from pydantic import AfterValidator, BaseModel, ConfigDict, field_validator

from tai42_contract.channels.addresses import address_when_present
from tai42_contract.utc_instant import utc_instant


def _aware_deadline(value: datetime) -> datetime:
    # A naive deadline compared against an aware ``now()`` raises TypeError at use time.
    return utc_instant(value, "timeout_at")


#: A question's ``timeout_at``: a timezone-aware instant, kept in UTC.
QuestionDeadline = Annotated[datetime, AfterValidator(_aware_deadline)]


class DeliveredQuestion(BaseModel):
    """The question's id, the address it goes to and the identity it goes from. Frozen."""

    model_config = ConfigDict(frozen=True)

    interaction_id: str
    recipient: str | None = None  # None -> the channel's own default recipient
    sender_identity: str | None = None  # None -> the channel's own default identity

    @field_validator("recipient")
    @classmethod
    def _recipient_non_empty(cls, value: str | None) -> str | None:
        return address_when_present(value, "recipient")
