"""The owner's write of a named record over the access-control store's transport: its reads, lock and refusals."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import ClassVar

import pytest
from tai42_contract.ownership import (
    KindNoun,
    OwnedKind,
    OwnedRecord,
    OwnerEndedError,
    OwnershipAct,
    OwnershipLevel,
    OwnerUnboundError,
    RecordOutOfReachError,
)
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.ownership.owner_write import owners_upsert, owners_write

from .._fakes.caller_identity import bound_caller_identity
from .._fakes.ownership_check import set_ownership_gate
from ..access_control.conftest import FakeAccessControlPg, install_access_control_pg

KIND = OwnedKind(level=OwnershipLevel.TEAM, key="widgets", noun=KindNoun(one="widget", many="widgets"))

_SHARE = "SELECT pg_advisory_xact_lock_shared(%s)"
_RECORD_LOCK = "SELECT count(pg_advisory_xact_lock(%s, key)) FROM unnest(%s::int4[]) AS key"
_PRINCIPALS = (
    "SELECT user_id, kind, display_name, created_by, disabled, created_at FROM access_control_principals "
    "WHERE user_id = ANY(%s)"
)


class _Widget(OwnedRecord):
    ownership_kind: ClassVar[OwnedKind] = KIND


def _reading[R: OwnedRecord](record: R | None) -> Callable[[], Awaitable[R | None]]:
    async def read() -> R | None:
        return record

    return read


def _stored(owner: str) -> Callable[[], Awaitable[_Widget]]:
    async def read() -> _Widget:
        return _Widget(owner=owner)

    return read


@pytest.fixture
def pg(monkeypatch: pytest.MonkeyPatch) -> FakeAccessControlPg:
    """Access control on over a fake access-control database holding ``alice`` and the disabled ``bob``."""
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", "test")
    reset_all_settings()
    fake = FakeAccessControlPg()
    fake.add_principal("alice")
    fake.add_principal("bob", disabled=True)
    install_access_control_pg(monkeypatch, fake)
    set_ownership_gate(monkeypatch, enable=True)
    return fake


async def test_the_owner_s_write_reads_and_decides_under_the_share_with_the_record_locked(pg: FakeAccessControlPg):
    with bound_caller_identity("alice"):
        async with owners_write(KIND, "w1", OwnershipAct.EDIT, feature="widgets", read=_stored("alice")) as record:
            written = record.owner

    assert written == "alice"
    assert pg.executed == [_SHARE, _RECORD_LOCK, _PRINCIPALS]


async def test_an_owner_s_write_of_another_s_record_is_refused_before_any_standing_read(pg: FakeAccessControlPg):
    with bound_caller_identity("alice"), pytest.raises(RecordOutOfReachError):
        async with owners_write(KIND, "w1", OwnershipAct.EDIT, feature="widgets", read=_stored("carol")):
            raise AssertionError("a refused write never enters its body")

    assert pg.executed == [_SHARE, _RECORD_LOCK]


@pytest.mark.parametrize("owner", ["bob", "carol"])
async def test_an_owner_s_write_by_an_ended_owner_is_refused(pg: FakeAccessControlPg, owner: str):
    with (
        bound_caller_identity(owner),
        pytest.raises(OwnerEndedError, match=f"^a record of kind widget cannot be owned by principal {owner}: "),
    ):
        async with owners_write(KIND, "w1", OwnershipAct.DELETE, feature="widgets", read=_stored(owner)):
            raise AssertionError("a refused write never enters its body")


async def test_an_upsert_of_a_new_name_holds_the_creator_s_standing(pg: FakeAccessControlPg):
    with bound_caller_identity("alice"):
        async with owners_upsert(KIND, "w1", feature="widgets", read=_reading(None)) as existing:
            assert existing is None

    assert pg.executed == [_SHARE, _RECORD_LOCK, _PRINCIPALS]
    with pytest.raises(OwnerUnboundError):
        async with owners_upsert(KIND, "w1", feature="widgets", read=_reading(None)):
            raise AssertionError("a refused write never enters its body")


async def test_an_upsert_of_a_stored_name_is_its_owner_s_edit(pg: FakeAccessControlPg):
    with bound_caller_identity("alice"):
        async with owners_upsert(KIND, "w1", feature="widgets", read=_reading(_Widget(owner="alice"))) as existing:
            assert existing == _Widget(owner="alice")
        with pytest.raises(RecordOutOfReachError):
            async with owners_upsert(KIND, "w1", feature="widgets", read=_reading(_Widget(owner="carol"))):
                raise AssertionError("a refused write never enters its body")


async def test_with_access_control_off_the_record_is_read_and_decided_and_nothing_is_locked(
    monkeypatch: pytest.MonkeyPatch,
):
    fake = FakeAccessControlPg()
    install_access_control_pg(monkeypatch, fake)
    set_ownership_gate(monkeypatch, enable=False)

    async with owners_write(KIND, "w1", OwnershipAct.EDIT, feature="widgets", read=_stored("carol")) as record:
        assert record.owner == "carol"
    async with owners_upsert(KIND, "w1", feature="widgets", read=_reading(None)) as existing:
        assert existing is None

    assert fake.executed == []
