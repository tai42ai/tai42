"""The refusal of a preset name another record or tool already holds."""

from __future__ import annotations

from tai42_skeleton.app import instance
from tai42_skeleton.operations import ConflictError


async def refuse_taken_name(name: str) -> None:
    """Raise the refusal of a new preset name ``name`` that is already held.

    In order: the quarantine 409, the live-tool collision 409, the duplicate-preset 409 — the
    quarantine verdict winning for a name that would also collide. The name's tool-name safety is
    the caller's check, made before this one.
    """
    mgr = instance.app.preset_manager
    if mgr.is_quarantined(name):
        raise ConflictError(f"a quarantined preset {name!r} exists — delete the quarantined record first")
    if await mgr.name_conflicts(name):
        raise ConflictError(f"preset name {name!r} collides with an existing tool")
    if mgr.is_registered(name):
        raise ConflictError(f"preset {name!r} already exists")
