"""The owner's write of a named record over the access-control store's transport: its reads, lock and refusals."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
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
    UpsertDecision,
)

from tai42_skeleton.ownership.owner_write import owners_upsert, owners_write, record_held

from .._fakes.caller_identity import bound_caller_identity
from .._fakes.ownership_check import set_ownership_gate
from ..access_control.conftest import (
    PRINCIPALS_READ_SQL,
    RECORD_LOCK_SQL,
    SHARE_LOCK_SQL,
    TRANSFER_LANDED_SQL,
    UNLANDED_TRANSFERS_SQL,
    FakeAccessControlPg,
    install_access_control_pg,
)

KIND = OwnedKind(
    level=OwnershipLevel.TEAM, key="widgets", feature="widgets", noun=KindNoun(one="widget", many="widgets")
)
MOVED_AT = datetime(2026, 1, 2, 3, 4, tzinfo=UTC)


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


async def test_a_record_held_is_locked_under_the_share_and_nothing_is_checked(pg: FakeAccessControlPg):
    async with record_held(KIND, "w1"):
        assert pg.executed == [SHARE_LOCK_SQL, RECORD_LOCK_SQL]
    assert pg.executed == [SHARE_LOCK_SQL, RECORD_LOCK_SQL]


async def test_the_owner_s_write_reads_the_record_after_the_share_and_the_lock_and_before_the_standing(
    pg: FakeAccessControlPg,
):
    seen_at_read: list[str] = []

    async def read() -> _Widget:
        seen_at_read.extend(pg.executed)
        return _Widget(owner="alice")

    with bound_caller_identity("alice"):
        async with owners_write(KIND, "w1", OwnershipAct.EDIT, read=read) as record:
            written = record.owner
            seen_in_body = list(pg.executed)

    assert written == "alice"
    assert seen_at_read == [SHARE_LOCK_SQL, RECORD_LOCK_SQL]
    assert seen_in_body == [SHARE_LOCK_SQL, RECORD_LOCK_SQL, PRINCIPALS_READ_SQL, UNLANDED_TRANSFERS_SQL]
    assert pg.executed == seen_in_body


def _moved(owner: str, at: datetime) -> Callable[[], Awaitable[_Widget]]:
    async def read() -> _Widget:
        return _Widget(owner=owner, transferred_by=owner, transferred_at=at)

    return read


async def test_an_owner_s_write_marks_a_cut_transfer_its_record_shows_landed_before_its_body(pg: FakeAccessControlPg):
    pg.add_cut_transfer(KIND.key, "w1", former_owner="carol", owner="alice", transferred_at=MOVED_AT)
    other = pg.add_cut_transfer(KIND.key, "w2", former_owner="carol", owner="alice", transferred_at=MOVED_AT)

    with bound_caller_identity("alice"):
        async with owners_write(KIND, "w1", OwnershipAct.DELETE, read=_moved("alice", MOVED_AT)) as record:
            assert record.transferred_at == MOVED_AT
            assert TRANSFER_LANDED_SQL in pg.executed

    assert [row["id"] for row in pg.transfers if row["landed_at"] is None] == [other]
    assert len(pg.transfers) == 2


@pytest.mark.parametrize(
    "read",
    [_stored("alice"), _moved("alice", datetime(2025, 1, 1, tzinfo=UTC))],
    ids=["never-moved", "moved-by-an-earlier-transfer"],
)
async def test_an_owner_s_write_leaves_a_cut_transfer_its_record_does_not_show_as_it_is(
    pg: FakeAccessControlPg, read: Callable[[], Awaitable[_Widget]]
):
    pg.add_cut_transfer(KIND.key, "w1", former_owner="alice", owner="carol", transferred_at=MOVED_AT)

    with bound_caller_identity("alice"):
        async with owners_write(KIND, "w1", OwnershipAct.EDIT, read=read):
            assert pg.executed[-1] == UNLANDED_TRANSFERS_SQL

    assert [row["landed_at"] for row in pg.transfers] == [None]


async def test_a_refused_owner_s_write_leaves_a_cut_transfer_as_it_is(pg: FakeAccessControlPg):
    pg.add_cut_transfer(KIND.key, "w1", former_owner="alice", owner="carol", transferred_at=MOVED_AT)

    with bound_caller_identity("alice"), pytest.raises(RecordOutOfReachError):
        async with owners_write(KIND, "w1", OwnershipAct.EDIT, read=_moved("carol", MOVED_AT)):
            raise AssertionError("a refused write never enters its body")

    assert [row["landed_at"] for row in pg.transfers] == [None]


async def test_an_upsert_marks_a_cut_transfer_its_record_shows_landed_and_leaves_one_of_an_absent_record(
    pg: FakeAccessControlPg,
):
    pg.add_cut_transfer(KIND.key, "w1", former_owner="carol", owner="alice", transferred_at=MOVED_AT)
    pg.add_cut_transfer(KIND.key, "w2", former_owner="carol", owner="alice", transferred_at=MOVED_AT)

    with bound_caller_identity("alice"):
        async with owners_upsert(KIND, "w1", read=_moved("alice", MOVED_AT)):
            pass
        async with owners_upsert(KIND, "w2", read=_reading(None)):
            pass

    assert [(row["name"], row["landed_at"] is not None) for row in pg.transfers] == [("w1", True), ("w2", False)]


async def test_an_owner_s_write_of_another_s_record_is_refused_before_any_standing_read(pg: FakeAccessControlPg):
    with bound_caller_identity("alice"), pytest.raises(RecordOutOfReachError):
        async with owners_write(KIND, "w1", OwnershipAct.EDIT, read=_stored("carol")):
            raise AssertionError("a refused write never enters its body")

    assert pg.executed == [SHARE_LOCK_SQL, RECORD_LOCK_SQL]


@pytest.mark.parametrize("owner", ["bob", "carol"])
async def test_an_owner_s_write_by_an_ended_owner_is_refused(pg: FakeAccessControlPg, owner: str):
    with (
        bound_caller_identity(owner),
        pytest.raises(OwnerEndedError, match=f"^a record of kind widget cannot be owned by principal {owner}: "),
    ):
        async with owners_write(KIND, "w1", OwnershipAct.DELETE, read=_stored(owner)):
            raise AssertionError("a refused write never enters its body")


async def test_an_upsert_of_a_new_name_holds_the_creator_s_standing_and_decides_it_the_owner(
    pg: FakeAccessControlPg,
):
    with bound_caller_identity("alice"):
        async with owners_upsert(KIND, "w1", read=_reading(None)) as decided:
            assert decided == UpsertDecision(owner="alice", record=None)

    assert pg.executed == [SHARE_LOCK_SQL, RECORD_LOCK_SQL, PRINCIPALS_READ_SQL, UNLANDED_TRANSFERS_SQL]
    with pytest.raises(OwnerUnboundError):
        async with owners_upsert(KIND, "w1", read=_reading(None)):
            raise AssertionError("a refused write never enters its body")


async def test_an_upsert_of_a_stored_name_is_its_owner_s_edit_the_record_s_owner_decided(pg: FakeAccessControlPg):
    with bound_caller_identity("alice"):
        async with owners_upsert(KIND, "w1", read=_reading(_Widget(owner="alice"))) as decided:
            assert decided == UpsertDecision(owner="alice", record=_Widget(owner="alice"))
        with pytest.raises(RecordOutOfReachError):
            async with owners_upsert(KIND, "w1", read=_reading(_Widget(owner="carol"))):
                raise AssertionError("a refused write never enters its body")


async def test_with_access_control_off_the_record_is_read_and_decided_and_nothing_is_locked(
    monkeypatch: pytest.MonkeyPatch,
):
    fake = FakeAccessControlPg()
    install_access_control_pg(monkeypatch, fake)
    set_ownership_gate(monkeypatch, enable=False)

    async with record_held(KIND, "w1") as share:
        assert share is None
    async with owners_write(KIND, "w1", OwnershipAct.EDIT, read=_stored("carol")) as record:
        assert record.owner == "carol"
    async with owners_upsert(KIND, "w1", read=_reading(None)) as decided:
        assert decided == UpsertDecision(owner="deployment", record=None)

    assert fake.executed == []
