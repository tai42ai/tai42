"""Tests for ``ChannelSettlement`` — one delivered question whose end reached the platform by a path that is not the
channel's own forwarded reply."""

from __future__ import annotations

import pytest
from pydantic import ValidationError


def test_settlement_is_exported_from_the_channels_package():
    import tai42_contract.channels as channels
    from tai42_contract.channels.settlement import ChannelSettlement, SettlementEnd

    assert channels.ChannelSettlement is ChannelSettlement
    assert channels.SettlementEnd is SettlementEnd
    assert {"ChannelSettlement", "SettlementEnd"} <= set(channels.__all__)


@pytest.mark.parametrize("end", ["answered", "expired", "withdrawn"])
def test_settlement_carries_the_id_the_address_and_the_end(end: str):
    from tai42_contract.channels import ChannelSettlement

    settlement = ChannelSettlement(interaction_id="int-1", recipient="alice", end=end)  # type: ignore[arg-type]
    assert settlement.interaction_id == "int-1"
    assert settlement.recipient == "alice"
    assert settlement.end == end


def test_settlement_recipient_defaults_to_none():
    from tai42_contract.channels import ChannelSettlement

    assert ChannelSettlement(interaction_id="int-1", end="answered").recipient is None
    assert ChannelSettlement(interaction_id="int-1", recipient=None, end="answered").recipient is None


@pytest.mark.parametrize("blank", ["", "   "])
def test_settlement_refuses_a_blank_recipient(blank: str):
    from tai42_contract.channels import ChannelSettlement

    with pytest.raises(ValidationError, match="recipient"):
        ChannelSettlement(interaction_id="int-1", recipient=blank, end="answered")


@pytest.mark.parametrize("end", ["cancelled", "", None])
def test_settlement_refuses_an_end_outside_the_three(end: object):
    from tai42_contract.channels import ChannelSettlement

    with pytest.raises(ValidationError, match="end"):
        ChannelSettlement(interaction_id="int-1", recipient="alice", end=end)  # type: ignore[arg-type]


def test_settlement_names_its_end():
    from tai42_contract.channels import ChannelSettlement

    with pytest.raises(ValidationError, match="end"):
        ChannelSettlement(interaction_id="int-1", recipient="alice")  # type: ignore[call-arg]


def test_settlement_is_frozen():
    from tai42_contract.channels import ChannelSettlement

    settlement = ChannelSettlement(interaction_id="int-1", recipient="alice", end="answered")
    with pytest.raises(ValidationError):
        settlement.recipient = "bob"  # type: ignore[misc]
