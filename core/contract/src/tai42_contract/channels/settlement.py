"""``ChannelSettlement``: a delivered question that ended before its deadline."""

from __future__ import annotations

from typing import Literal, TypeIs, get_args

from pydantic import field_validator

from tai42_contract.channels.addresses import address_when_present
from tai42_contract.channels.delivered_question import DeliveredQuestion, QuestionDeadline

#: How a delivered question ended before its deadline.
SettlementEnd = Literal["answered", "withdrawn"]


def is_settlement_end(value: str) -> TypeIs[SettlementEnd]:
    """Whether ``value`` is one of the ends a :class:`ChannelSettlement` carries."""
    return value in get_args(SettlementEnd)


class ChannelSettlement(DeliveredQuestion):
    """One delivered question that ended: release what the channel kept for it and settle what its medium shows.

    ``interaction_id``, ``recipient``, ``sender_identity`` and ``timeout_at`` are the facts the
    channel was handed at delivery: the id of the question, the address and the sending identity the
    :class:`ChannelDelivery` carried (each ``None`` when the delivery named none, so the channel
    resolves its own default exactly as its ``deliver`` did) and the question's deadline. ``end`` is how the
    question ended: ``answered`` or ``withdrawn``.
    """

    timeout_at: QuestionDeadline  # tz-aware; the deadline the ChannelDelivery carried
    end: SettlementEnd

    @field_validator("sender_identity")
    @classmethod
    def _sender_identity_non_empty(cls, value: str | None) -> str | None:
        return address_when_present(value, "sender_identity")
