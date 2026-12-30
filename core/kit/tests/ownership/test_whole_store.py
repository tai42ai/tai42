"""The ownership registration of a kind whose store reads its records whole."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import ClassVar

import pytest
from tai42_contract.ownership import (
    KindNoun,
    LockRecords,
    OwnedKind,
    OwnedRecord,
    OwnerRewrite,
    OwnershipLevel,
    RecordOutOfReachError,
    RemovedRecords,
)

from tai42_kit.ownership import whole_store_registration

_KIND = OwnedKind(
    level=OwnershipLevel.TEAM, key="widgets", feature="widgets", noun=KindNoun(one="widget", many="widgets")
)


class _Widget(OwnedRecord):
    ownership_kind: ClassVar[OwnedKind] = _KIND


_STORED = [("a", _Widget(owner="alice")), ("b", _Widget(owner="bob")), ("c", _Widget(owner="alice"))]


async def _read_all() -> list[tuple[str, _Widget]]:
    return list(_STORED)


async def _rewrite(name: str, _as_read: _Widget, _record: _Widget) -> None:
    raise AssertionError(f"rewrote {name!r}")


async def test_records_named_answers_the_stored_records_among_the_names_asked() -> None:
    registration = whole_store_registration(_KIND, read_all=_read_all, rewrite=_rewrite)

    assert await registration.records_named({"c", "a", "absent"}) == [_STORED[0], _STORED[2]]
    assert await registration.records_named({"absent"}) == []


async def test_a_rewrite_hands_the_store_the_record_handed_in_and_the_record_derived_from_it() -> None:
    rewrites: list[tuple[str, _Widget, _Widget]] = []

    async def recording(name: str, as_read: _Widget, new: _Widget) -> None:
        rewrites.append((name, as_read, new))

    registration = whole_store_registration(_KIND, read_all=_read_all, rewrite=recording)
    await registration.write_enabled("b", _STORED[1][1], False)

    assert rewrites == [("b", _STORED[1][1], _STORED[1][1].rewritten({"enabled": False}))]
    assert rewrites[0][2].enabled is False


async def test_a_moved_record_keeps_its_sharing_and_names_no_key() -> None:
    held = _Widget(owner="alice", visibility="shared", shared_with=["bob"], runs_as="k-1", runs_as_fingerprint="fp")
    rewrites: list[_Widget] = []

    async def recording(_name: str, _as_read: _Widget, new: _Widget) -> None:
        rewrites.append(new)

    moved_at = datetime(2026, 1, 2, tzinfo=UTC)
    registration = whole_store_registration(_KIND, read_all=_read_all, rewrite=recording)
    move = OwnerRewrite(name="a", owner="ada", transferred_by="ada", transferred_at=moved_at)
    await registration.rewrite_owner(move, held)

    assert rewrites == [
        _Widget(owner="ada", visibility="shared", shared_with=["bob"], transferred_by="ada", transferred_at=moved_at)
    ]


async def test_a_write_of_a_record_handed_in_reads_the_store_no_more() -> None:
    stored = {f"w{i}": _Widget(owner="alice", visibility="shared", shared_with=["bob"]) for i in range(20)}
    reads = 0

    async def counted() -> list[tuple[str, _Widget]]:
        nonlocal reads
        reads += 1
        return list(stored.items())

    async def store(name: str, _as_read: _Widget, new: _Widget) -> None:
        stored[name] = new

    registration = whole_store_registration(_KIND, read_all=counted, rewrite=store)
    held = await registration.records_named(stored)
    write_sharing = registration.write_sharing
    assert write_sharing is not None
    moved_at = datetime(2026, 1, 2, tzinfo=UTC)
    for name, record in held:
        await write_sharing(name, record, None)
    for name, record in held:
        move = OwnerRewrite(name=name, owner="ada", transferred_by="ada", transferred_at=moved_at)
        await registration.rewrite_owner(move, record)
    for name, record in held:
        await registration.write_enabled(name, record, False)

    assert reads == 1


async def test_the_optional_entries_are_handed_on_as_given() -> None:
    async def remove_with_owner(owner: str, names: Sequence[str]) -> list[str]:
        raise AssertionError(f"removed {names} of {owner}")

    async def told(removed: RemovedRecords, _lock: LockRecords) -> None:
        raise AssertionError(f"told {removed}")

    def label(record: _Widget) -> str:
        return f"widget of {record.owner}"

    registration = whole_store_registration(
        _KIND,
        read_all=_read_all,
        rewrite=_rewrite,
        remove_with_owner=remove_with_owner,
        told=told,
        share_route="/api/widgets/{name}/share",
        label=label,
    )

    assert registration.remove_with_owner is remove_with_owner
    assert registration.told is told
    assert registration.share_route == "/api/widgets/{name}/share"
    assert registration.label is label


async def test_a_kind_naming_no_optional_entry_registers_none() -> None:
    registration = whole_store_registration(_KIND, read_all=_read_all, rewrite=_rewrite)

    assert registration.remove_with_owner is None
    assert registration.told is None
    assert registration.share_route is None
    assert registration.label is None


_SHARED = [
    ("a", _Widget(owner="alice", visibility="shared", shared_with=["bob", "ada"])),
    ("b", _Widget(owner="bob")),
    ("c", _Widget(owner="alice", visibility="shared", shared_with="*")),
    ("d", _Widget(owner="cleo", visibility="shared", shared_with=["bob"], runs_as="k-1", runs_as_fingerprint="fp")),
]


async def _read_shared() -> list[tuple[str, _Widget]]:
    return list(_SHARED)


async def test_the_listing_by_sharee_names_the_records_shared_with_the_principal_by_name() -> None:
    list_by_sharee = whole_store_registration(_KIND, read_all=_read_shared, rewrite=_rewrite).list_by_sharee

    assert list_by_sharee is not None
    assert await list_by_sharee("bob") == ["a", "d"]
    assert await list_by_sharee("alice") == []


async def test_a_sharing_write_changes_the_sharing_alone_and_hands_the_store_the_record_handed_in() -> None:
    rewrites: list[tuple[str, _Widget, _Widget]] = []

    async def recording(name: str, as_read: _Widget, new: _Widget) -> None:
        rewrites.append((name, as_read, new))

    write_sharing = whole_store_registration(_KIND, read_all=_read_shared, rewrite=recording).write_sharing
    assert write_sharing is not None
    await write_sharing("a", _SHARED[0][1], ["ada"])
    await write_sharing("d", _SHARED[3][1], None)

    assert rewrites == [
        ("a", _SHARED[0][1], _Widget(owner="alice", visibility="shared", shared_with=["ada"])),
        ("d", _SHARED[3][1], _Widget(owner="cleo", runs_as="k-1", runs_as_fingerprint="fp")),
    ]


async def test_a_sharing_write_the_store_refuses_is_out_of_reach() -> None:
    async def moved_since(name: str, _as_read: _Widget, _new: _Widget) -> None:
        raise RecordOutOfReachError(_KIND, name)

    write_sharing = whole_store_registration(_KIND, read_all=_read_shared, rewrite=moved_since).write_sharing
    assert write_sharing is not None
    with pytest.raises(RecordOutOfReachError):
        await write_sharing("a", _SHARED[0][1], None)


async def test_a_personal_kind_registers_no_listing_by_sharee_and_no_sharing_write() -> None:
    personal = OwnedKind(
        level=OwnershipLevel.PERSONAL, key="lockers", feature="lockers", noun=KindNoun(one="locker", many="lockers")
    )
    registration = whole_store_registration(personal, read_all=_read_all, rewrite=_rewrite)

    assert registration.list_by_sharee is None
    assert registration.write_sharing is None
