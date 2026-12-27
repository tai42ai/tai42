"""The ownership registration of a kind whose store reads its records whole."""

from __future__ import annotations

from typing import ClassVar

import pytest
from tai42_contract.ownership import KindNoun, OwnedKind, OwnedRecord, OwnershipLevel, RecordOutOfReachError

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


async def test_a_rewrite_hands_the_store_the_record_it_read_and_the_record_derived_from_it() -> None:
    rewrites: list[tuple[str, _Widget, _Widget]] = []

    async def recording(name: str, as_read: _Widget, new: _Widget) -> None:
        rewrites.append((name, as_read, new))

    registration = whole_store_registration(_KIND, read_all=_read_all, rewrite=recording)
    await registration.write_enabled("b", False)

    assert rewrites == [("b", _STORED[1][1], _STORED[1][1].rewritten({"enabled": False}))]
    assert rewrites[0][2].enabled is False


async def test_a_rewrite_of_a_name_with_no_record_is_out_of_reach_before_any_store_write() -> None:
    registration = whole_store_registration(_KIND, read_all=_read_all, rewrite=_rewrite)

    with pytest.raises(RecordOutOfReachError):
        await registration.write_enabled("absent", False)
