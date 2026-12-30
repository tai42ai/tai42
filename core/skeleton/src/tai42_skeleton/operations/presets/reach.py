"""The stored presets the acting principal reads in a list, each with its ownership record and active body.

The population every preset answer names presets from: its rows and their ``uses`` /
``used_by`` cross-references.
"""

from __future__ import annotations

from dataclasses import dataclass

from tai42_contract.presets import PresetBody, PresetOwnership

from tai42_skeleton.app import instance
from tai42_skeleton.operations.presets.ownership import presets_in_reach


@dataclass(frozen=True, slots=True)
class ReachedPreset:
    """One stored preset in the caller's reach: its ownership record, its active version and that version's body."""

    ownership: PresetOwnership
    active_version: int
    body: PresetBody


async def presets_read_in_reach() -> dict[str, ReachedPreset]:
    """Every stored preset the acting principal reads in a list, keyed by name, in name order.

    One batched read of the active bodies and one of the ownership records; a deployment with
    no skeleton database stores no preset, so it answers ``{}`` and reads no ownership.
    """
    versioned = await instance.app.presets.list_active_versioned_bodies()
    if not versioned:
        return {}
    ownership = dict(await instance.app.presets.store.list_preset_ownership())
    reached = await presets_in_reach(ownership)
    return {
        name: ReachedPreset(ownership=ownership[name], active_version=active.version, body=active.body)
        for name, active in versioned.items()
        if name in reached
    }


def reached_bodies(reached: dict[str, ReachedPreset]) -> dict[str, PresetBody]:
    """The active body of each preset of ``reached``, by name."""
    return {name: preset.body for name, preset in reached.items()}
