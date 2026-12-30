"""The access-off ownership stand-in: it records each registration and check, refuses a use of a
disabled record, keeps every record in reach and yields the record an owner's write reads, checked."""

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

_KIND = OwnedKind(
    level=OwnershipLevel.TEAM, key="widgets", feature="widgets", noun=KindNoun(one="widget", many="widgets")
)


class _Widget(OwnedRecord):
    ownership_kind: ClassVar[OwnedKind] = _KIND


async def test_a_use_of_a_disabled_record_is_refused_and_every_check_recorded() -> None:
    ownership = AccessOffOwnership()
    await ownership.check(_Widget(owner="alice"), OwnershipAct.USE, name="a")
    await ownership.check(_Widget(owner="alice", enabled=False), OwnershipAct.READ, name="b")
    with pytest.raises(RecordDisabledError):
        await ownership.check(_Widget(owner="alice", enabled=False), OwnershipAct.USE, name="c")
    assert ownership.checks == [(OwnershipAct.USE, "a"), (OwnershipAct.READ, "b"), (OwnershipAct.USE, "c")]


async def _reading(record: _Widget | None) -> _Widget | None:
    return record


async def _holding(record: _Widget) -> _Widget:
    return record


async def test_every_sharing_is_recorded_and_none_refused() -> None:
    ownership = AccessOffOwnership()
    for share_with in (["alice"], "*", None):
        await ownership.check_share_with(share_with)
    assert ownership.shares == [["alice"], "*", None]


async def test_every_record_is_in_reach() -> None:
    ownership = AccessOffOwnership()
    keyed = [("a", _Widget(owner="alice")), ("b", _Widget(owner="bob"))]
    assert await ownership.in_reach(keyed) == keyed


async def test_a_record_held_checks_nothing() -> None:
    ownership = AccessOffOwnership()
    async with ownership.record_held(_KIND, "a"):
        pass
    assert ownership.checks == []


async def test_an_owner_s_write_yields_the_record_read_once_its_act_is_checked() -> None:
    ownership = AccessOffOwnership()
    widget = _Widget(owner="bob")
    async with ownership.owners_write(_KIND, "a", OwnershipAct.EDIT, read=lambda: _holding(widget)) as held:
        assert held is widget
    with pytest.raises(RecordDisabledError):
        async with ownership.owners_write(
            _KIND, "b", OwnershipAct.USE, read=lambda: _holding(_Widget(owner="bob", enabled=False))
        ):
            pytest.fail("a refused write enters no body")
    assert ownership.checks == [(OwnershipAct.EDIT, "a"), (OwnershipAct.USE, "b")]


async def test_an_upsert_checks_an_existing_record_for_an_edit_and_gives_a_create_to_the_acting_principal() -> None:
    ownership = AccessOffOwnership(acting="alice")
    async with ownership.owners_upsert(_KIND, "new", read=lambda: _reading(None)) as created:
        assert (created.owner, created.record) == ("alice", None)
    widget = _Widget(owner="bob")
    async with ownership.owners_upsert(_KIND, "old", read=lambda: _reading(widget)) as edited:
        assert (edited.owner, edited.record) == ("bob", widget)
    assert ownership.checks == [(OwnershipAct.EDIT, "old")]


async def test_a_create_is_the_acting_principal_s_and_checks_nothing() -> None:
    ownership = AccessOffOwnership(acting="alice")
    async with ownership.owned_create(_KIND) as owner:
        assert owner == "alice"
    assert ownership.checks == []
