"""The owned record behind a tool: a preset's or a custom connector's, for the tool itself and each branch of it."""

from __future__ import annotations

from collections.abc import Collection

from tai42_contract.ownership import OwnedRecord

from tai42_skeleton.app import instance
from tai42_skeleton.connectors.custom.ownership import stored_connector
from tai42_skeleton.connectors.custom.store import custom_connectors_ownership
from tai42_skeleton.operations.presets.ownership import stored_ownership
from tai42_skeleton.tools.dispatch_gate import owned_behind


async def record_behind(tool_name: str) -> tuple[str, OwnedRecord] | None:
    """The owned record behind ``tool_name``, after its name; ``None`` for a tool nobody owns.

    Raises :class:`~tai42_contract.ownership.RecordOutOfReachError` where the record is gone.
    """
    presets, connectors = owned_behind(instance.app, [tool_name])
    if tool_name in presets:
        return presets[tool_name], await stored_ownership(presets[tool_name])
    if tool_name in connectors:
        return connectors[tool_name], await stored_connector(connectors[tool_name])
    return None


async def records_behind(tool_names: Collection[str]) -> dict[str, OwnedRecord | None]:
    """The owned record behind each of ``tool_names``, ``None`` where it is gone; a tool nobody owns is left out.

    Each kind's records are read once, and only where one of them stands behind a name.
    """
    presets, connectors = owned_behind(instance.app, tool_names)
    behind: dict[str, OwnedRecord | None] = {}
    if presets:
        owned = dict(await instance.app.presets.store.list_preset_ownership())
        behind |= {tool: owned.get(name) for tool, name in presets.items()}
    if connectors:
        stored = dict(await custom_connectors_ownership())
        behind |= {tool: stored.get(name) for tool, name in connectors.items()}
    return behind


__all__ = ["record_behind", "records_behind"]
