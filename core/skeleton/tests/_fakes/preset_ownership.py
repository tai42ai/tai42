"""The ownership record a test's directly stored preset carries."""

from __future__ import annotations

from tai42_contract.presets import PresetOwnership

#: A preset owned by the deployment's own principal, private: the owner of every record with access control off.
DEPLOYMENT_PRESET = PresetOwnership(owner="deployment")

#: :data:`DEPLOYMENT_PRESET` as the versioned store holds it on a preset document.
DEPLOYMENT_PRESET_FIELDS = DEPLOYMENT_PRESET.model_dump(mode="json")
