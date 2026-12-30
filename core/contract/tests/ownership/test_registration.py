"""The registration shape an owned kind hands the ownership registry, the refusal texts and the facet."""

from __future__ import annotations

import asyncio
import dataclasses
from collections.abc import Collection, Sequence
from datetime import UTC, datetime
from typing import ClassVar, Literal

import pytest
from pydantic import ValidationError

from tai42_contract.errors import ErrorKind
from tai42_contract.ownership import (
    ExistenceQuery,
    HeldNameGoneError,
    KindNoun,
    LockRecords,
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
    RemovedRecords,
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
        self.sharings: list[tuple[str, list[str] | Literal["*"] | None]] = []

    async def list_by_owner(self, owner: str) -> Sequence[OwnedRecordRow]:
        return [row for row in self.rows if row.owner == owner]

    async def list_for_existence(self, query: ExistenceQuery) -> Sequence[OwnedRecordRow]:
        return self.rows[: query.limit]

    async def rewrite_owner(self, rewrite: OwnerRewrite, _record: OwnedRecord) -> None:
        self.rewrites.append(rewrite)

    async def write_enabled(self, name: str, _record: OwnedRecord, enabled: bool) -> None:
        self.enabled_writes.append((name, enabled))

    async def list_by_sharee(self, principal: str) -> Sequence[str]:
        return [name for name, share_with in self.sharings if share_with is not None and principal in share_with]

    async def write_sharing(self, name: str, _record: OwnedRecord, share_with: list[str] | Literal["*"] | None) -> None:
        self.sharings.append((name, share_with))

    async def remove_with_owner(self, owner: str, names: Sequence[str]) -> Sequence[str]:
        return [row.name for row in self.rows if row.owner == owner and row.name in names]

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


def test_a_registration_carries_its_kind_and_its_stores_entries():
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
        await registration.rewrite_owner(rewrite, _Widget(owner="alice"))
        await registration.write_enabled("a", _Widget(owner="alice"), False)
        assert await remove_with_owner("alice", ["a"]) == ["a"]
        assert await registration.records_named({"a", "absent"}) == [("a", _Widget(owner="alice"))]

    asyncio.run(drive())

    assert registration.kind.level is OwnershipLevel.PERSONAL
    assert registration.kind.key == "lockers"
    assert registration.kind.noun == KindNoun(one="locker", many="lockers")
    assert store.rewrites == [rewrite]
    assert store.enabled_writes == [("a", False)]


def test_a_registration_lists_by_sharee_and_writes_a_sharing_through_its_store():
    store = _Store()
    registration = dataclasses.replace(
        _registration(TEAM_KIND, store, removes=False),
        list_by_sharee=store.list_by_sharee,
        write_sharing=store.write_sharing,
    )
    list_by_sharee, write_sharing = registration.list_by_sharee, registration.write_sharing
    assert list_by_sharee is not None
    assert write_sharing is not None

    async def drive() -> None:
        await write_sharing("a", _Widget(owner="alice"), ["bob"])
        assert await list_by_sharee("bob") == ["a"]

    asyncio.run(drive())


def test_a_registration_naming_no_optional_entry_has_none():
    registration = _registration(TEAM_KIND, _Store(), removes=False)

    assert registration.remove_with_owner is None
    assert registration.told is None
    assert registration.list_by_sharee is None
    assert registration.write_sharing is None
    assert registration.share_route is None
    assert registration.label is None


def test_a_team_kind_carries_a_removal_of_its_owner_s_records():
    remove_with_owner = _registration(TEAM_KIND, _Store(), removes=True).remove_with_owner
    assert remove_with_owner is not None

    async def drive() -> None:
        assert await remove_with_owner("alice", ["a"]) == ["a"]

    asyncio.run(drive())


def test_a_kind_is_told_what_was_removed_and_names_its_share_route_and_label():
    heard: list[RemovedRecords] = []
    locked: list[str] = []

    async def lock(names: Collection[str]) -> None:
        locked.extend(names)

    async def told(removed: RemovedRecords, lock: LockRecords) -> None:
        heard.append(removed)
        await lock(["a"])

    def widget_label(record: OwnedRecord) -> str:
        return f"widget of {record.owner}"

    registration = dataclasses.replace(
        _registration(TEAM_KIND, _Store(), removes=False),
        told=told,
        share_route="/api/widgets/{name}/share",
        label=widget_label,
    )
    removed = RemovedRecords(kind=PERSONAL_KIND, names=("l1", "l2"), served_names=("l1__open",))
    act, label = registration.told, registration.label
    assert act is not None
    assert label is not None

    async def drive() -> None:
        await act(removed, lock)

    asyncio.run(drive())

    assert heard == [removed]
    assert locked == ["a"]
    assert registration.share_route == "/api/widgets/{name}/share"
    assert label(_Widget(owner="alice")) == "widget of alice"


def test_removed_records_of_a_kind_serving_no_tool_have_no_served_names():
    assert RemovedRecords(kind=TEAM_KIND, names=("a",)).served_names == ()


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


def test_a_held_name_that_is_gone_is_a_missing_file_of_the_not_found_kind():
    gone = HeldNameGoneError("widget w1 does not exist (deleted)")

    assert isinstance(gone, FileNotFoundError)
    assert str(gone) == "widget w1 does not exist (deleted)"
    assert gone.__tai_error_kind__ is ErrorKind.NOT_FOUND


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
