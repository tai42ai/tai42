"""The access-off ownership stand-in: it records each registration and check, refuses a use of a
disabled record, keeps every record in reach and owns a write by the owner given."""

from __future__ import annotations

from typing import ClassVar

import pytest
from tai42_contract.ownership import (
    KindNoun,
    OwnedKind,
    OwnedRecord,
    OwnershipAct,
    OwnershipLevel,
    RecordDisabledError,
)

from tai42_kit.ownership.testing import AccessOffOwnership

_KIND = OwnedKind(level=OwnershipLevel.TEAM, key="widgets", noun=KindNoun(one="widget", many="widgets"))


class _Widget(OwnedRecord):
    ownership_kind: ClassVar[OwnedKind] = _KIND


async def test_a_use_of_a_disabled_record_is_refused_and_every_check_recorded() -> None:
    ownership = AccessOffOwnership()
    await ownership.check(_Widget(owner="alice"), OwnershipAct.USE, name="a", feature="f")
    await ownership.check(_Widget(owner="alice", enabled=False), OwnershipAct.READ, name="b", feature="f")
    with pytest.raises(RecordDisabledError):
        await ownership.check(_Widget(owner="alice", enabled=False), OwnershipAct.USE, name="c", feature="f")
    assert ownership.checks == [(OwnershipAct.USE, "a"), (OwnershipAct.READ, "b"), (OwnershipAct.USE, "c")]


async def test_every_record_is_in_reach_and_a_write_is_owned_as_given() -> None:
    ownership = AccessOffOwnership()
    keyed = [("a", _Widget(owner="alice")), ("b", _Widget(owner="bob"))]
    assert await ownership.in_reach(keyed, feature="f") == keyed
    async with ownership.owned_write(_KIND, "bob") as owner:
        assert owner == "bob"
