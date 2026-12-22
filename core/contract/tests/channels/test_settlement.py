"""Tests for ``ChannelSettlement`` — one delivered question whose end reached the platform by a path that is not the
channel's own forwarded reply."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

_DEADLINE = datetime(2030, 1, 1, 12, 0, tzinfo=UTC)


def test_settlement_is_exported_from_the_channels_package():
    import tai42_contract.channels as channels
    from tai42_contract.channels.settlement import ChannelSettlement, SettlementEnd, is_settlement_end

    assert channels.ChannelSettlement is ChannelSettlement
    assert channels.SettlementEnd is SettlementEnd
    assert channels.is_settlement_end is is_settlement_end
    assert {"ChannelSettlement", "SettlementEnd", "is_settlement_end"} <= set(channels.__all__)


@pytest.mark.parametrize("end", ["answered", "withdrawn"])
def test_settlement_carries_the_id_the_address_the_deadline_and_the_end(end: str):
    from tai42_contract.channels import ChannelSettlement

    settlement = ChannelSettlement(interaction_id="int-1", recipient="alice", timeout_at=_DEADLINE, end=end)  # type: ignore[arg-type]
    assert settlement.interaction_id == "int-1"
    assert settlement.recipient == "alice"
    assert settlement.timeout_at == _DEADLINE
    assert settlement.end == end


def test_settlement_recipient_defaults_to_none():
    from tai42_contract.channels import ChannelSettlement

    assert ChannelSettlement(interaction_id="int-1", timeout_at=_DEADLINE, end="answered").recipient is None
    assert (
        ChannelSettlement(interaction_id="int-1", recipient=None, timeout_at=_DEADLINE, end="answered").recipient
        is None
    )


@pytest.mark.parametrize("blank", ["", "   "])
def test_settlement_refuses_a_blank_recipient(blank: str):
    from tai42_contract.channels import ChannelSettlement

    with pytest.raises(ValidationError, match="recipient"):
        ChannelSettlement(interaction_id="int-1", recipient=blank, timeout_at=_DEADLINE, end="answered")


def test_settlement_sender_identity_defaults_to_none_and_carries_an_identity():
    from tai42_contract.channels import ChannelSettlement

    assert ChannelSettlement(interaction_id="int-1", timeout_at=_DEADLINE, end="answered").sender_identity is None
    settlement = ChannelSettlement(interaction_id="int-1", sender_identity="acme", timeout_at=_DEADLINE, end="answered")
    assert settlement.sender_identity == "acme"


@pytest.mark.parametrize("blank", ["", "   "])
def test_settlement_refuses_a_blank_sender_identity(blank: str):
    from tai42_contract.channels import ChannelSettlement

    with pytest.raises(ValidationError, match="sender_identity"):
        ChannelSettlement(interaction_id="int-1", sender_identity=blank, timeout_at=_DEADLINE, end="answered")


def test_settlement_names_its_deadline():
    from tai42_contract.channels import ChannelSettlement

    with pytest.raises(ValidationError, match="timeout_at"):
        ChannelSettlement(interaction_id="int-1", recipient="alice", end="answered")  # type: ignore[call-arg]


def test_settlement_refuses_a_naive_deadline():
    from tai42_contract.channels import ChannelSettlement

    with pytest.raises(ValidationError, match="timezone-aware"):
        ChannelSettlement(interaction_id="int-1", timeout_at=datetime(2030, 1, 1, 12, 0), end="answered")


def test_settlement_normalizes_its_deadline_to_utc():
    from tai42_contract.channels import ChannelSettlement

    local = datetime(2030, 1, 1, 14, 0, tzinfo=timezone(timedelta(hours=2)))
    settlement = ChannelSettlement(interaction_id="int-1", timeout_at=local, end="answered")
    assert settlement.timeout_at == _DEADLINE
    assert settlement.timeout_at.tzinfo is UTC


@pytest.mark.parametrize("end", ["expired", "cancelled", "", None])
def test_settlement_refuses_an_end_outside_the_two(end: object):
    from tai42_contract.channels import ChannelSettlement

    with pytest.raises(ValidationError, match="end"):
        ChannelSettlement(interaction_id="int-1", recipient="alice", timeout_at=_DEADLINE, end=end)  # type: ignore[arg-type]


def test_settlement_names_its_end():
    from tai42_contract.channels import ChannelSettlement

    with pytest.raises(ValidationError, match="end"):
        ChannelSettlement(interaction_id="int-1", recipient="alice", timeout_at=_DEADLINE)  # type: ignore[call-arg]


def test_settlement_is_frozen():
    from tai42_contract.channels import ChannelSettlement

    settlement = ChannelSettlement(interaction_id="int-1", recipient="alice", timeout_at=_DEADLINE, end="answered")
    with pytest.raises(ValidationError):
        settlement.recipient = "bob"  # type: ignore[misc]


@pytest.mark.parametrize(("value", "is_end"), [("answered", True), ("withdrawn", True), ("expired", False)])
def test_is_settlement_end_accepts_the_two_ends_alone(value: str, is_end: bool):
    from tai42_contract.channels import is_settlement_end

    assert is_settlement_end(value) is is_end
