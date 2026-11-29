"""The owned write's owner-standing read, over the access-control store's transport."""

from __future__ import annotations

from collections.abc import Collection
from typing import Any

import pytest
from tai42_contract.ownership import KindNoun, OwnedKind, OwnerEndedError, OwnershipLevel, OwnerUnboundError
from tai42_kit.settings import reset_all_settings

import tai42_skeleton.access_control.store as store_module
from tai42_skeleton.access_control.settings import AccessControlSettings
from tai42_skeleton.access_control.store import PostgresAccessControlStore
from tai42_skeleton.ownership import standing as standing_module
from tai42_skeleton.ownership.standing import owned_write, owned_writes

from ..access_control.conftest import FakeAccessControlPg, make_pg_ctx

KIND = OwnedKind(level=OwnershipLevel.TEAM, key="widgets", noun=KindNoun(one="widget", many="widgets"))


@pytest.fixture
def pg(monkeypatch: pytest.MonkeyPatch) -> FakeAccessControlPg:
    """Access control on over a fake access-control database holding ``alice`` and the disabled ``bob``."""
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", "test")
    reset_all_settings()
    fake = FakeAccessControlPg()
    fake.add_principal("alice")
    fake.add_principal("bob", disabled=True)
    monkeypatch.setattr(store_module, "client_ctx", make_pg_ctx(fake))

    async def _standing_pool(role: str) -> FakeAccessControlPg:
        assert role == store_module.STANDING_ROLE
        return fake

    monkeypatch.setattr(store_module, "dedicated_pool", _standing_pool)
    monkeypatch.setattr(standing_module, "access_control_settings", lambda: AccessControlSettings(enable=True))
    return fake


@pytest.fixture
def share_reads(monkeypatch: pytest.MonkeyPatch, pg: FakeAccessControlPg) -> list[list[str]]:
    """The ids each share of the principal guard's lock read, one entry per share."""
    reads: list[list[str]] = []
    real = PostgresAccessControlStore.principals_under_shared_guard

    def recording(self: PostgresAccessControlStore, user_ids: Collection[str]) -> Any:
        reads.append(sorted(user_ids))
        return real(self, user_ids)

    monkeypatch.setattr(PostgresAccessControlStore, "principals_under_shared_guard", recording)
    return reads


async def test_a_live_owner_writes_under_a_share_of_the_principal_guard(pg: FakeAccessControlPg):
    written: list[str] = []

    async with owned_write(KIND, "alice") as owner:
        written.append(owner)

    assert written == ["alice"]
    assert pg.executed[0] == "SELECT pg_advisory_xact_lock_shared(%s)"
    assert pg.executed[1].startswith("SELECT user_id, kind, display_name, created_by, disabled, created_at")


@pytest.mark.parametrize("owner", ["bob", "carol"])
async def test_a_write_owned_by_an_ended_principal_is_refused(pg: FakeAccessControlPg, owner: str):
    entered = False

    with pytest.raises(
        OwnerEndedError,
        match=f"^a record of kind widget cannot be owned by principal {owner}: the principal has ended$",
    ):
        async with owned_write(KIND, owner):
            entered = True

    assert not entered


@pytest.mark.parametrize("owner", [None, ""])
async def test_a_write_with_no_owner_is_refused(pg: FakeAccessControlPg, owner: str | None):
    with pytest.raises(
        OwnerUnboundError, match=r"^a record of kind widget has no owner: the acting principal is unbound$"
    ):
        async with owned_write(KIND, owner):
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
    assert pg.executed == [
        "SELECT pg_advisory_xact_lock_shared(%s)",
        "SELECT user_id, kind, display_name, created_by, disabled, created_at FROM access_control_principals "
        "WHERE user_id = ANY(%s)",
    ]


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
    monkeypatch.setattr(store_module, "client_ctx", make_pg_ctx(fake))
    monkeypatch.setattr(standing_module, "access_control_settings", lambda: AccessControlSettings(enable=False))

    async with owned_write(KIND, "deployment") as owner:
        assert owner == "deployment"
    async with owned_writes(KIND, ["deployment", "alice"]):
        pass

    assert fake.executed == []
