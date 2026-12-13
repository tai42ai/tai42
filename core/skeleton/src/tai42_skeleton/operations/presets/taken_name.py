"""The refusal of a preset name another record or tool already holds."""

from __future__ import annotations

import sys

from tai42_skeleton.app import instance
from tai42_skeleton.operations import BadRequestError, ConflictError

# This submodule's own package generation, captured at import time (a reload builds a
# fresh package + submodules together, so each generation's submodule reads its OWN
# package). ``_agent_tool_names`` is read through it at call time, so a test's
# ``monkeypatch.setattr`` on the package attribute is honored.
_pkg = sys.modules["tai42_skeleton.operations.presets"]


async def refuse_taken_name(name: str) -> None:
    """Raise the refusal of a new preset name ``name`` that is already held.

    In order: the quarantine 409, the live-tool collision 409, the agent tool-name collision
    400, the duplicate-preset 409 — the quarantine verdict winning for a name that would also
    collide. The name's tool-name safety is the caller's check, made before this one.
    """
    mgr = instance.app.preset_manager
    if mgr.is_quarantined(name):
        raise ConflictError(f"a quarantined preset {name!r} exists — delete the quarantined record first")
    if await mgr.name_conflicts(name):
        raise ConflictError(f"preset name {name!r} collides with an existing tool")
    # An agent's registration name is already a live tool (caught above), but its
    # ``tool_name`` may not be — keep a preset name off that set too so one agent-name
    # space stays unambiguous.
    if name in _pkg._agent_tool_names():
        raise BadRequestError(f"preset name {name!r} collides with an agent tool name")
    if mgr.is_registered(name):
        raise ConflictError(f"preset {name!r} already exists")
