"""The registry of the kinds of place, with neutral kinds."""

from __future__ import annotations

from collections.abc import Sequence

import pytest
from tai42_contract.media_formats import ConversionLine
from tai42_contract.ownership import KindNoun, OwnedKind, OwnershipLevel

from tai42_skeleton.media_formats import places
from tai42_skeleton.media_formats.places import (
    ConversionPlaceKind,
    ConversionPlaceRecord,
    conversion_place_kind,
    conversion_place_kinds,
    register_conversion_place_kind,
)


async def _operation() -> None:
    raise AssertionError("the registry runs no operation")


async def _list_in_reach() -> Sequence[ConversionPlaceRecord]:
    raise AssertionError("the registry lists no record")


async def _write_lines(name: str, lines: Sequence[ConversionLine]) -> ConversionPlaceRecord:
    raise AssertionError("the registry writes no record")


def _place_kind(key: str, *, save_name_argument: str = "name") -> ConversionPlaceKind:
    return ConversionPlaceKind(
        kind=OwnedKind(level=OwnershipLevel.TEAM, key=key, feature=key, noun=KindNoun(one=key, many=key)),
        list_operation=_operation,
        save_operation=_operation,
        save_name_argument=save_name_argument,
        list_in_reach=_list_in_reach,
        write_lines=_write_lines,
    )


@pytest.fixture(autouse=True)
def _empty_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(places, "_KINDS", {})


def test_a_kind_is_found_by_its_owned_kinds_key():
    widgets, gadgets = _place_kind("widgets"), _place_kind("gadgets")
    register_conversion_place_kind(widgets)
    register_conversion_place_kind(gadgets)
    assert conversion_place_kind("widgets") is widgets
    assert conversion_place_kind("gadgets") is gadgets
    assert conversion_place_kinds() == (widgets, gadgets)


def test_a_key_no_kind_is_registered_under_has_none():
    assert conversion_place_kind("widgets") is None
    assert conversion_place_kinds() == ()


def test_a_kind_registered_again_replaces_the_one_before_in_its_place():
    register_conversion_place_kind(_place_kind("widgets"))
    gadgets = _place_kind("gadgets")
    register_conversion_place_kind(gadgets)
    again = _place_kind("widgets", save_name_argument="widget_name")
    register_conversion_place_kind(again)
    assert conversion_place_kinds() == (again, gadgets)
