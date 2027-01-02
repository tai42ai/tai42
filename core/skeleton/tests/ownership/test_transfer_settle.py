"""A cut transfer's settlement over the access-control store's transport: what is read under the caller's locks, what
is committed on a transaction of its own, and what is left to the completer."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from tai42_contract.ownership import OwnedRecord
from tai42_kit.clients.impl.postgres_testing import Query

from tai42_skeleton.ownership import transfer_settle
from tai42_skeleton.ownership.team_thing_transfer import complete_transfer
from tai42_skeleton.ownership.transfer_rows import TransferRow
from tai42_skeleton.ownership.transfer_settle import settle_transfers_on

from .._fakes.team_kinds import WIDGETS, Widget, installed_team_kinds
from ..access_control.conftest import (
    RECORD_LOCK_SQL,
    SHARE_LOCK_SQL,
    TRANSFER_DELETE_SQL,
    TRANSFER_LANDED_SQL,
    TRANSFER_READ_SQL,
    UNLANDED_TRANSFERS_SQL,
    FakeAccessControlPg,
)

MOVED_AT = datetime(2026, 1, 2, 3, 4, tzinfo=UTC)
MOVED = Widget(owner="alice", transferred_by="alice", transferred_at=MOVED_AT)


class _LockHolder:
    """The connection whose transaction holds the records' locks: the statements run on it, answered by ``pg``."""

    def __init__(self, pg: FakeAccessControlPg) -> None:
        self._conn = pg.connection()
        self._pg = pg
        self.executed: list[str] = []

    def cursor(self) -> Any:
        cursor = self._conn.cursor()
        execute = cursor.execute

        async def recorded(query: Query, params: tuple[Any, ...] = ()) -> None:
            await execute(query, params)
            self.executed.append(self._pg.executed[-1])

        cursor.execute = recorded
        return cursor


def _cut(pg: FakeAccessControlPg, name: str = "w1", *, former_owner: str = "carol") -> str:
    return pg.add_cut_transfer(WIDGETS.key, name, former_owner=former_owner, owner="alice", transferred_at=MOVED_AT)


async def test_a_transfer_its_record_shows_is_marked_landed_on_a_transaction_ended_before_the_return(
    pg: FakeAccessControlPg,
) -> None:
    _cut(pg)
    locks = _LockHolder(pg)

    await settle_transfers_on(locks, WIDGETS.key, ("w1",), {"w1": MOVED})

    assert locks.executed == [UNLANDED_TRANSFERS_SQL]
    assert pg.executed[:2] == [UNLANDED_TRANSFERS_SQL, TRANSFER_LANDED_SQL]
    assert "FROM principal_ends" in pg.executed[2]
    assert (pg.transactions_opened, pg.open_transactions) == (1, 0)
    assert [row["landed_at"] is not None for row in pg.transfers] == [True]


_NOT_SHOWN = pytest.mark.parametrize("records", [{"w1": Widget(owner="carol")}, {}], ids=["never-moved", "gone"])


@_NOT_SHOWN
async def test_a_transfer_no_record_shows_is_left_as_it_is_and_no_transaction_is_opened(
    pg: FakeAccessControlPg, records: dict[str, OwnedRecord]
) -> None:
    cut = _cut(pg)
    locks = _LockHolder(pg)

    await settle_transfers_on(locks, WIDGETS.key, ("w1",), records)

    assert pg.executed == locks.executed == [UNLANDED_TRANSFERS_SQL]
    assert pg.transactions_opened == 0
    assert [(row["id"], row["landed_at"]) for row in pg.transfers] == [(cut, None)]


@_NOT_SHOWN
async def test_the_completer_deletes_a_transfer_no_record_shows_under_the_record_s_lock_and_tells_nobody(
    pg: FakeAccessControlPg, monkeypatch: pytest.MonkeyPatch, records: dict[str, OwnedRecord]
) -> None:
    store = installed_team_kinds(monkeypatch)[WIDGETS.key]
    store.records = dict(records)
    _cut(pg)
    (row,) = pg.transfers

    await complete_transfer(TransferRow(**row), "h")

    assert pg.executed == [
        SHARE_LOCK_SQL,
        RECORD_LOCK_SQL,
        UNLANDED_TRANSFERS_SQL,
        TRANSFER_READ_SQL,
        TRANSFER_DELETE_SQL,
    ]
    assert pg.transfers == []


async def test_several_transfers_are_settled_by_former_owner_on_one_transaction(
    pg: FakeAccessControlPg, monkeypatch: pytest.MonkeyPatch
) -> None:
    _cut(pg, "w1", former_owner="dora")
    _cut(pg, "w2", former_owner="carol")
    released: list[str] = []

    async def recorded(_conn: Any, principal: str, _kind: str, _name: str) -> None:
        released.append(principal)

    monkeypatch.setattr(transfer_settle, "release_pass_claim_on", recorded)

    await settle_transfers_on(_LockHolder(pg), WIDGETS.key, ("w1", "w2"), {"w1": MOVED, "w2": MOVED})

    assert released == ["carol", "dora"]
    assert pg.transactions_opened == 1


async def test_with_no_transfer_to_settle_no_transaction_is_opened(pg: FakeAccessControlPg) -> None:
    locks = _LockHolder(pg)

    await settle_transfers_on(locks, WIDGETS.key, ("w1",), {"w1": MOVED})

    assert pg.executed == locks.executed == [UNLANDED_TRANSFERS_SQL]
    assert pg.transactions_opened == 0
