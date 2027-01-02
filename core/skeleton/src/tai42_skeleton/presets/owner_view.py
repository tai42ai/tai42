"""Whose the texts of a preset's body are when it is saved or bound."""

from __future__ import annotations

from tai42_kit.db import component_store_configured
from tai42_kit.presets import PresetGoneError, preset_owner

from tai42_skeleton.access_control.deployment import DEPLOYMENT_PRINCIPAL
from tai42_skeleton.db.discovery import SKELETON_COMPONENT
from tai42_skeleton.ownership.standing import acting_owner
from tai42_skeleton.template.stored_uses import TextHolder

__all__ = ["texts_owner"]


def texts_owner(preset: str) -> TextHolder:
    """Reads, once at the first ask, whose the texts of a body saved or bound under ``preset`` are.

    They are its record's owner's. Where no record stands yet they are its creator's: the acting
    principal, or the deployment where the platform creates it for itself.
    """
    read: str | None = None

    async def owner() -> str:
        nonlocal read
        if read is None:
            read = await _record_or_creator(preset)
        return read

    return owner


async def _record_or_creator(preset: str) -> str:
    # A deployment with no skeleton database stores no preset.
    if component_store_configured(SKELETON_COMPONENT):
        try:
            return await preset_owner(preset)
        except PresetGoneError:
            pass
    return acting_owner() or DEPLOYMENT_PRINCIPAL
