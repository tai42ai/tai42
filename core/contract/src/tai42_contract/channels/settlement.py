"""``ChannelSettlement``: a delivered question that ended by a path other than the channel's own forwarded reply."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal, TypeIs, get_args

from pydantic import BaseModel, ConfigDict, field_validator

#: How a delivered question ended before its deadline.
SettlementEnd = Literal["answered", "withdrawn"]


def is_settlement_end(value: str) -> TypeIs[SettlementEnd]:
    """Whether ``value`` is one of the ends a :class:`ChannelSettlement` carries."""
    return value in get_args(SettlementEnd)


class ChannelSettlement(BaseModel):
    """One delivered question that ended: release what the channel kept for it and settle what its medium shows.

    ``interaction_id``, ``recipient``, ``sender_identity`` and ``timeout_at`` are the facts the
    channel was handed at delivery: the id of the question, the address and the sending identity the
    :class:`ChannelDelivery` carried (each ``None`` when the delivery named none, so the channel
    resolves its own default exactly as its ``deliver`` did) and the question's deadline. ``end`` is how the
    question ended: ``answered`` or ``withdrawn``.
    """

    model_config = ConfigDict(frozen=True)

    interaction_id: str
    recipient: str | None = None  # the address the ChannelDelivery carried; None -> the channel's own default
    sender_identity: str | None = None  # the identity the ChannelDelivery carried; None -> the channel's own default
    timeout_at: datetime  # tz-aware; the deadline the ChannelDelivery carried
    end: SettlementEnd

    @field_validator("recipient")
    @classmethod
    def _recipient_non_empty(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("recipient must be a non-empty address when present")
        return value

    @field_validator("sender_identity")
    @classmethod
    def _sender_identity_non_empty(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("sender_identity must be a non-empty address when present")
        return value

    @field_validator("timeout_at")
    @classmethod
    def _ensure_tz_aware(cls, value: datetime) -> datetime:
        # A naive deadline compared against an aware ``now()`` raises TypeError at use time.
        if value.tzinfo is None:
            raise ValueError("timeout_at must be timezone-aware (UTC)")
        return value.astimezone(UTC)
