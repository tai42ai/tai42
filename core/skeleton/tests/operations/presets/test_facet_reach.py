"""What a plugin may ask about the reach of a preset and of a list of them, asked by a plugin of these tests' own."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.ownership import OwnershipAct, RecordDisabledError, RecordOutOfReachError
from tai42_contract.presets import PresetOwnership

from tai42_skeleton.app import instance

from ..._coroutine_running import run_within
from ..._fakes.caller_reach import CALLER, bound_caller
from ..._fakes.ownership_check import set_ownership_gate
from ..._fakes.preset_ownership import store_preset_body
from .conftest import _manifest


@pytest.fixture(autouse=True)
def _gate_on(versioning_pg: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    set_ownership_gate(monkeypatch, enable=True)


_READS_PRESETS = {"presets": "read"}
_OUT_OF_REACH = r"^preset {name} is not yours or does not exist$"


class _NotesPlugin:
    """A plugin that keeps one note beside each preset: read by who reads the preset, changed by its owner."""

    def __init__(self, notes: dict[str, str]) -> None:
        self.notes = notes

    async def read(self, preset: str) -> str:
        await tai42_app.presets.reached(preset, OwnershipAct.READ)
        return self.notes[preset]

    async def change(self, preset: str, note: str) -> None:
        await tai42_app.presets.reached(preset, OwnershipAct.EDIT)
        self.notes[preset] = note

    async def listed(self) -> list[str]:
        keyed = await tai42_app.presets.store.list_preset_ownership()
        return sorted(name for name, _ in await tai42_app.ownership.in_reach(keyed) if name in self.notes)


async def _plugin_over(ownerships: Iterable[tuple[str, PresetOwnership]]) -> _NotesPlugin:
    notes: dict[str, str] = {}
    for name, ownership in ownerships:
        await store_preset_body(name, "weather", ownership=ownership.model_dump(mode="json"))
        notes[name] = f"about {name}"
    return _NotesPlugin(notes)


def _shared(*sharees: str, enabled: bool = True) -> PresetOwnership:
    return PresetOwnership(owner="alice", visibility="shared", shared_with=list(sharees), enabled=enabled)


def test_the_owner_reads_and_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    async def body() -> None:
        plugin = await _plugin_over([("mine", PresetOwnership(owner=CALLER))])
        with bound_caller(monkeypatch, _READS_PRESETS):
            assert await plugin.read("mine") == "about mine"
            await plugin.change("mine", "new")
            assert await plugin.listed() == ["mine"]
            assert await tai42_app.presets.reached("mine", OwnershipAct.EDIT) == PresetOwnership(owner=CALLER)
        assert plugin.notes == {"mine": "new"}

    run_within(instance.app.app_context(_manifest()), body)


def test_a_sharee_reads_and_does_not_change(monkeypatch: pytest.MonkeyPatch) -> None:
    async def body() -> None:
        plugin = await _plugin_over([("shared", _shared(CALLER))])
        with bound_caller(monkeypatch, _READS_PRESETS):
            assert await plugin.read("shared") == "about shared"
            assert await plugin.listed() == ["shared"]
            with pytest.raises(RecordOutOfReachError, match=_OUT_OF_REACH.format(name="shared")):
                await plugin.change("shared", "new")
        assert plugin.notes == {"shared": "about shared"}

    run_within(instance.app.app_context(_manifest()), body)


def test_a_sharee_whose_role_does_not_read_presets_reaches_none(monkeypatch: pytest.MonkeyPatch) -> None:
    async def body() -> None:
        plugin = await _plugin_over([("shared", _shared(CALLER))])
        with bound_caller(monkeypatch, {"hooks": "read"}):
            assert await plugin.listed() == []
            with pytest.raises(RecordOutOfReachError, match=_OUT_OF_REACH.format(name="shared")):
                await plugin.read("shared")

    run_within(instance.app.app_context(_manifest()), body)


def test_a_sharee_is_told_a_preset_is_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    async def body() -> None:
        plugin = await _plugin_over([("off", _shared(CALLER, enabled=False))])
        with bound_caller(monkeypatch, _READS_PRESETS):
            assert await plugin.listed() == []
            with pytest.raises(RecordDisabledError, match=r"^preset off is disabled$"):
                await plugin.read("off")

    run_within(instance.app.app_context(_manifest()), body)


@pytest.mark.parametrize("admin", [False, True])
@pytest.mark.parametrize("act", list(OwnershipAct))
def test_a_stranger_s_preset_and_an_absent_one_are_refused_alike(
    monkeypatch: pytest.MonkeyPatch, act: OwnershipAct, admin: bool
) -> None:
    async def body() -> None:
        plugin = await _plugin_over([("private", PresetOwnership(owner="alice")), ("team", _shared("bob"))])
        with bound_caller(monkeypatch, _READS_PRESETS, admin=admin):
            assert await plugin.listed() == []
            for name in ("private", "team", "absent"):
                with pytest.raises(RecordOutOfReachError, match=_OUT_OF_REACH.format(name=name)):
                    await tai42_app.presets.reached(name, act)

    run_within(instance.app.app_context(_manifest()), body)
