"""The owned write's owner-standing read, over the access-control store's transport."""

from __future__ import annotations

from collections.abc import Collection
from typing import Any

import pytest
from tai42_contract.ownership import KindNoun, OwnedKind, OwnerEndedError, OwnershipLevel, OwnerUnboundError

from tai42_skeleton.access_control.principals_mixin import SharedPrincipalGuard
from tai42_skeleton.access_control.settings import AccessControlSettings
from tai42_skeleton.ownership import standing as standing_module
from tai42_skeleton.ownership.standing import owned_writes

from ..access_control.conftest import (
    PRINCIPALS_READ_SQL,
    SHARE_LOCK_SQL,
    FakeAccessControlPg,
    install_access_control_pg,
)

KIND = OwnedKind(
    level=OwnershipLevel.TEAM, key="widgets", feature="widgets", noun=KindNoun(one="widget", many="widgets")
)


@pytest.fixture
def share_reads(monkeypatch: pytest.MonkeyPatch, pg: FakeAccessControlPg) -> list[list[str]]:
    """The ids each share of the principal guard's lock read, one entry per share."""
    reads: list[list[str]] = []
    real = SharedPrincipalGuard.read_principals

    def recording(self: SharedPrincipalGuard, user_ids: Collection[str]) -> Any:
        reads.append(sorted(user_ids))
        return real(self, user_ids)

    monkeypatch.setattr(SharedPrincipalGuard, "read_principals", recording)
    return reads


async def test_a_live_owner_writes_under_a_share_of_the_principal_guard(pg: FakeAccessControlPg):
    written: list[str] = []

    async with owned_writes(KIND, ["alice"]):
        written.append("alice")

    assert written == ["alice"]
    assert pg.executed[:2] == [SHARE_LOCK_SQL, PRINCIPALS_READ_SQL]


@pytest.mark.parametrize("owner", ["bob", "carol"])
async def test_a_write_owned_by_an_ended_principal_is_refused(pg: FakeAccessControlPg, owner: str):
    entered = False

    with pytest.raises(
        OwnerEndedError,
        match=f"^a record of kind widget cannot be owned by principal {owner}: the principal has ended$",
    ):
        async with owned_writes(KIND, [owner]):
            entered = True

    assert not entered


@pytest.mark.parametrize("owner", [None, ""])
async def test_a_write_with_no_owner_is_refused(pg: FakeAccessControlPg, owner: str | None):
    with pytest.raises(
        OwnerUnboundError, match=r"^a record of kind widget has no owner: the acting principal is unbound$"
    ):
        async with owned_writes(KIND, [owner]):
            pass

    assert pg.executed == []


async def test_a_write_of_many_owners_reads_them_all_under_one_share_in_one_query(
    pg: FakeAccessControlPg, share_reads: list[list[str]]
):
    pg.add_principal("carol")
    entered = False

    async with owned_writes(KIND, ["carol", "alice", "carol"]):
        entered = True

    assert entered
    assert share_reads == [["alice", "carol"]]
    assert pg.executed == [SHARE_LOCK_SQL, PRINCIPALS_READ_SQL]


async def test_a_write_of_many_owners_is_refused_for_the_first_ended_owner_in_id_order(pg: FakeAccessControlPg):
    entered = False

    with pytest.raises(OwnerEndedError, match=r"^a record of kind widget cannot be owned by principal bob: "):
        async with owned_writes(KIND, ["dave", "alice", "bob"]):
            entered = True

    assert not entered


async def test_a_write_of_many_owners_with_an_empty_owner_is_refused_before_any_read(pg: FakeAccessControlPg):
    with pytest.raises(OwnerUnboundError):
        async with owned_writes(KIND, ["alice", None]):
            pass

    assert pg.executed == []


async def test_with_access_control_off_nothing_is_read(monkeypatch: pytest.MonkeyPatch):
    fake = FakeAccessControlPg()
    install_access_control_pg(monkeypatch, fake)
    monkeypatch.setattr(standing_module, "access_control_settings", lambda: AccessControlSettings(enable=False))

    async with owned_writes(KIND, ["deployment", "alice"]):
        pass

    assert fake.executed == []
