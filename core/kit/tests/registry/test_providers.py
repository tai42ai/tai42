"""The list of an act's providers: kept in registration order, one object once, emptied by a reset."""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_kit.registry import ProviderRegistry


class _Referees(ProviderRegistry[Callable[[], str]]):
    noun = "test referee"


def _first() -> str:
    return "first"


def _second() -> str:
    return "second"


def test_the_providers_are_held_in_registration_order() -> None:
    registry = _Referees()
    registry.register(_second)
    registry.register(_first)

    held = registry.all()

    assert held == [_second, _first]
    held.clear()
    assert registry.all() == [_second, _first]


def test_one_object_registered_twice_is_refused_by_its_noun_and_held_once() -> None:
    registry = _Referees()
    registry.register(_first)

    with pytest.raises(ValueError, match="this test referee is already registered"):
        registry.register(_first)

    assert registry.all() == [_first]


def test_a_reset_drops_every_provider_and_lets_one_register_again() -> None:
    registry = _Referees()
    registry.register(_first)

    registry.reset()

    assert registry.all() == []
    registry.register(_first)
    assert registry.all() == [_first]
