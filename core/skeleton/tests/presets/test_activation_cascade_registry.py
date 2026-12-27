"""The preset activation cascade registry — the body behind ``app.presets.register_activation_cascade``
(register / duplicate-raise / snapshot / reset) — and the facet over it."""

from __future__ import annotations

from collections.abc import Sequence

import pytest

from tai42_skeleton.presets.activation_cascades import PresetActivationCascadeRegistry


async def _first(_name: str) -> Sequence[str]:
    return []


async def _second(_name: str) -> Sequence[str]:
    return []


def test_registry_answers_a_base_tool_s_cascades_in_registration_order_as_a_copy() -> None:
    reg = PresetActivationCascadeRegistry()
    assert reg.for_base_tool("weather") == []
    reg.register("weather", _second)
    reg.register("echo", _first)
    reg.register("weather", _first)
    assert reg.for_base_tool("weather") == [_second, _first]
    assert reg.for_base_tool("echo") == [_first]
    reg.for_base_tool("weather").clear()
    assert reg.for_base_tool("weather") == [_second, _first]


def test_registry_rejects_one_cascade_twice_for_a_base_tool() -> None:
    reg = PresetActivationCascadeRegistry()
    reg.register("weather", _first)
    with pytest.raises(ValueError, match="this activation cascade is already registered for base tool 'weather'"):
        reg.register("weather", _first)
    assert reg.for_base_tool("weather") == [_first]


def test_registry_reset_clears() -> None:
    reg = PresetActivationCascadeRegistry()
    reg.register("weather", _first)
    reg.reset()
    assert reg.for_base_tool("weather") == []
