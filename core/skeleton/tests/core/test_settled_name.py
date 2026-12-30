"""The walk from a tool's name to the tool it runs."""

from __future__ import annotations

from tai42_contract.presets import PresetBody

from tai42_skeleton.core.settled_name import settle_name


class _Presets:
    def __init__(self, bases: dict[str, str]) -> None:
        self._bodies = {
            name: PresetBody(base_tool=base, description="d", fixed_kwargs={}, extensions=[])
            for name, base in bases.items()
        }

    def is_registered(self, name: str) -> bool:
        return name in self._bodies

    def get_spec(self, name: str) -> PresetBody:
        return self._bodies[name]


class _Branches:
    def __init__(self, bases: dict[str, str]) -> None:
        self._bases = bases

    def base_of(self, name: str) -> str:
        return self._bases.get(name, name)


def test_a_tools_own_name_settles_on_itself() -> None:
    assert settle_name("tool", presets=_Presets({}), branches=_Branches({})) == "tool"


def test_presets_and_branches_are_followed_in_any_order() -> None:
    presets = _Presets({"outer": "inner_x", "inner": "tool_x"})
    branches = _Branches({"outer_x": "outer", "inner_x": "inner", "tool_x": "tool"})
    settled = settle_name("outer_x", presets=presets, branches=branches)
    assert settled == "tool"


def test_a_missing_map_is_a_link_not_followed() -> None:
    presets = _Presets({"preset": "tool_x"})
    branches = _Branches({"tool_x": "tool"})
    assert settle_name("preset", presets=presets, branches=None) == "tool_x"
    assert settle_name("preset", presets=None, branches=branches) == "preset"


def test_a_cycle_ends_at_the_first_name_met_again() -> None:
    settled = settle_name("a", presets=_Presets({"a": "b", "b": "a"}), branches=_Branches({}))
    assert settled == "a"
