"""Which of the names an account's end lists a kind's removal takes."""

from __future__ import annotations

from typing import ClassVar

from tai42_contract.ownership import KindNoun, OwnedKind, OwnedRecord, OwnershipLevel

from tai42_kit.ownership import records_to_remove


class _Widget(OwnedRecord):
    ownership_kind: ClassVar[OwnedKind] = OwnedKind(
        level=OwnershipLevel.TEAM, key="widgets", feature="widgets", noun=KindNoun(one="widget", many="widgets")
    )


def test_the_owner_s_and_the_gone_are_taken_and_another_s_is_left() -> None:
    alices, bobs = _Widget(owner="alice"), _Widget(owner="bob")
    standing = [("a", alices), ("b", bobs), ("unlisted", alices)]

    assert records_to_remove("alice", ["gone", "a", "b"], standing) == {"gone": None, "a": alices}
