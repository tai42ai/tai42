"""A preset a test stores directly through the versioned store, and the ownership record it carries."""

from __future__ import annotations

from typing import Any

from tai42_contract.presets import PresetBody, PresetOwnership
from tai42_kit.presets.testing import StoredPresets

from tai42_skeleton.app import instance

#: A preset owned by the deployment's own principal, private: the owner of every record with access control off.
DEPLOYMENT_PRESET = PresetOwnership(owner="deployment")

#: :data:`DEPLOYMENT_PRESET` as the versioned store holds it on a preset document.
DEPLOYMENT_PRESET_FIELDS = DEPLOYMENT_PRESET.model_dump(mode="json")


def deployment_presets(*names: str) -> StoredPresets:
    """The presets facet of a stand-in app that stores ``names``, each the deployment's and fixing no argument."""
    presets = StoredPresets()
    for name in names:
        presets.put(name, owner=DEPLOYMENT_PRESET.owner)
    return presets


async def store_preset_body(
    name: str,
    base_tool: str,
    fixed_kwargs: dict[str, Any] | None = None,
    *,
    ownership: dict[str, Any] = DEPLOYMENT_PRESET_FIELDS,
) -> None:
    """Store an active preset body under ``name`` through the process app's versioned store, bypassing the
    create door's checks."""
    body = PresetBody(base_tool=base_tool, description="d", fixed_kwargs=fixed_kwargs or {}, extensions=[])
    await instance.app.versioning.store.create("preset", name, body.model_dump(), ownership=ownership)
