"""The registration shape an owned kind hands the ownership registry, the refusal texts and the facet."""

from __future__ import annotations

import asyncio
from collections.abc import Collection, Sequence
from datetime import UTC, datetime
from typing import ClassVar

import pytest
from pydantic import ValidationError

from tai42_contract.errors import ErrorKind
from tai42_contract.ownership import (
    ExistenceQuery,
    KindNoun,
    OwnedKind,
    OwnedKindRegistration,
    OwnedRecord,
    OwnedRecordRow,
    OwnerEndedError,
    OwnerRewrite,
    OwnershipLevel,
    OwnerUnboundError,
    RecordDisabledError,
    RecordOutOfReachError,
    existence_listed,
)

TEAM_KIND = OwnedKind(
    level=OwnershipLevel.TEAM, key="widgets", feature="widgets", noun=KindNoun(one="widget", many="widgets")
)
PERSONAL_KIND = OwnedKind(
    level=OwnershipLevel.PERSONAL, key="lockers", feature="lockers", noun=KindNoun(one="locker", many="lockers")
)


class _Widget(OwnedRecord):
    ownership_kind: ClassVar[OwnedKind] = TEAM_KIND


class _Store:
    """A store answering each registration entry from one in-memory row list."""

    def __init__(self) -> None:
        self.rows = [OwnedRecordRow(name="a", owner="alice", enabled=True)]
        self.rewrites: list[OwnerRewrite] = []
        self.enabled_writes: list[tuple[str, bool]] = []

    async def list_by_owner(self, owner: str) -> Sequence[OwnedRecordRow]:
        return [row for row in self.rows if row.owner == owner]

    async def list_for_existence(self, query: ExistenceQuery) -> Sequence[OwnedRecordRow]:
        return self.rows[: query.limit]

    async def rewrite_owner(self, rewrite: OwnerRewrite) -> None:
        self.rewrites.append(rewrite)

    async def write_enabled(self, name: str, enabled: bool) -> None:
        self.enabled_writes.append((name, enabled))

    async def remove_with_owner(self, owner: str) -> Sequence[str]:
        return [row.name for row in self.rows if row.owner == owner]

    async def records_named(self, names: Collection[str]) -> Sequence[tuple[str, OwnedRecord]]:
        return [(name, _Widget(owner="alice")) for name in sorted(names) if name == "a"]


def _registration(kind: OwnedKind, store: _Store, *, removes: bool) -> OwnedKindRegistration:
    return OwnedKindRegistration(
        kind=kind,
        list_by_owner=store.list_by_owner,
        list_for_existence=store.list_for_existence,
        rewrite_owner=store.rewrite_owner,
        write_enabled=store.write_enabled,
        records_named=store.records_named,
        remove_with_owner=store.remove_with_owner if removes else None,
    )


def test_a_registration_carries_the_eight_entries():
    store = _Store()
    registration = _registration(PERSONAL_KIND, store, removes=True)
    at = datetime(2026, 1, 1, tzinfo=UTC)
    rewrite = OwnerRewrite(name="a", owner="bob", transferred_by="admin", transferred_at=at)
    query = ExistenceQuery(caller="admin", owners=None, after_name=None, limit=1)
    remove_with_owner = registration.remove_with_owner
    assert remove_with_owner is not None

    async def drive() -> None:
        assert await registration.list_by_owner("alice") == store.rows
        assert await registration.list_for_existence(query) == store.rows
        await registration.rewrite_owner(rewrite)
        await registration.write_enabled("a", False)
        assert await remove_with_owner("alice") == ["a"]
        assert await registration.records_named({"a", "absent"}) == [("a", _Widget(owner="alice"))]

    asyncio.run(drive())

    assert registration.kind.level is OwnershipLevel.PERSONAL
    assert registration.kind.key == "lockers"
    assert registration.kind.noun == KindNoun(one="locker", many="lockers")
    assert store.rewrites == [rewrite]
    assert store.enabled_writes == [("a", False)]


def test_a_team_kind_registers_with_no_removal():
    registration = _registration(TEAM_KIND, _Store(), removes=False)

    assert registration.remove_with_owner is None


def test_a_team_kind_naming_a_removal_with_its_owner_is_refused():
    with pytest.raises(
        ValueError, match="widgets: a team kind passes with its owner's end and is never removed with it"
    ):
        _registration(TEAM_KIND, _Store(), removes=True)


def test_an_existence_page_asks_at_least_one_record():
    with pytest.raises(ValidationError):
        ExistenceQuery(caller="admin", owners=None, after_name=None, limit=0)


@pytest.mark.parametrize("key", ["", "Widgets", "trigger links", "-x"])
def test_a_kind_key_is_one_slug(key: str):
    with pytest.raises(ValidationError):
        OwnedKind(level=OwnershipLevel.TEAM, key=key, feature=key, noun=KindNoun(one="widget", many="widgets"))


def test_the_refusals_carry_their_texts_and_statuses():
    unbound = OwnerUnboundError(TEAM_KIND)
    ended = OwnerEndedError(TEAM_KIND, "carol")
    out_of_reach = RecordOutOfReachError(TEAM_KIND, "w1")
    disabled = RecordDisabledError(TEAM_KIND, "w1")

    assert str(unbound) == "a record of kind widget has no owner: the acting principal is unbound"
    assert str(ended) == "a record of kind widget cannot be owned by principal carol: the principal has ended"
    assert ended.owner == "carol"
    assert str(out_of_reach) == "widget w1 is not yours or does not exist"
    assert str(disabled) == "widget w1 is disabled"
    assert (unbound.status, unbound.__tai_error_kind__) == (403, ErrorKind.UNAUTHORIZED)
    assert (ended.status, ended.__tai_error_kind__) == (409, ErrorKind.CONFLICT)
    assert (out_of_reach.status, out_of_reach.__tai_error_kind__) == (404, ErrorKind.NOT_FOUND)
    assert (disabled.status, disabled.__tai_error_kind__) == (409, ErrorKind.CONFLICT)


def test_the_ownership_facet_raises_before_the_app_is_bound():
    from tai42_contract.app.handle import _TaiAppHandle  # pyright: ignore[reportPrivateUsage]

    handle = _TaiAppHandle()

    with pytest.raises(AttributeError, match="accessed before bind"):
        _ = handle.ownership


@pytest.mark.parametrize(
    ("owner", "fields", "listed"),
    [
        ("bob", {}, True),
        ("bob", {"enabled": False}, True),
        ("bob", {"visibility": "shared", "shared_with": "*", "enabled": False}, True),
        ("bob", {"visibility": "shared", "shared_with": "*"}, False),
        ("root", {"enabled": False}, True),
        ("root", {}, False),
    ],
    ids=["other-private", "other-disabled", "other-shared-disabled", "other-shared", "own-disabled", "own-enabled"],
)
def test_the_existence_view_lists_another_s_private_or_disabled_record_and_the_caller_s_own_disabled_one(
    owner: str, fields: dict[str, object], listed: bool
):
    record = _Widget.model_validate({"owner": owner, **fields})
    assert existence_listed("root", record) is listed
    assert bool(ExistenceQuery(caller="root", owners=None, after_name=None, limit=5).page([("w", record)])) is listed


@pytest.mark.parametrize(
    ("after_name", "limit", "page"),
    [(None, 2, ["a", "c"]), ("a", 2, ["c", "d"]), ("c", 5, ["d", "f"])],
    ids=["first", "after-a-name", "short-of-the-limit"],
)
def test_an_existence_page_is_the_listed_records_after_the_name_in_name_order_cut_at_the_limit(
    after_name: str | None, limit: int, page: list[str]
):
    records = [
        ("f", _Widget(owner="alice")),
        ("d", _Widget(owner="alice", enabled=False)),
        ("b", _Widget(owner="alice", visibility="shared", shared_with="*")),
        ("c", _Widget(owner="bob")),
        ("a", _Widget(owner="alice")),
    ]
    query = ExistenceQuery(caller="root", owners=None, after_name=after_name, limit=limit)

    assert [row.name for row in query.page(records)] == page
