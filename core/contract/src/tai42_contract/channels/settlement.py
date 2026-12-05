"""``ChannelSettlement``: a delivered question that ended by a path other than the channel's own forwarded reply."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, field_validator

#: How a delivered question ended before its deadline.
SettlementEnd = Literal["answered", "withdrawn"]


class ChannelSettlement(BaseModel):
    """One delivered question that ended: release what the channel kept for it and settle what its medium shows.

    ``interaction_id`` and ``recipient`` are the two facts the channel reserved under at
    delivery: the id of the question and the address the :class:`ChannelDelivery` carried
    (``None`` when the delivery named none, so the channel resolves its own default exactly
    as its ``deliver`` did). ``end`` is how the question ended: ``answered`` or ``withdrawn``.
    """

    model_config = ConfigDict(frozen=True)

    interaction_id: str
    recipient: str | None = None  # the address the ChannelDelivery carried; None -> the channel's own default
    end: SettlementEnd

    @field_validator("recipient")
    @classmethod
    def _recipient_non_empty(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("recipient must be a non-empty address when present")
        return value
