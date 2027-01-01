"""The process-wide preset-delete cascade registry — the body behind ``app.tools.register_delete_cascade``.

A holder of resources keyed on a preset/tool name registers an async cascade that, given a name
a delete removes, cleans up what it holds against that name. The delete calls EVERY registered
cascade once for each name it removes (the preset, then each extension branch tool bound off it),
only after every veto and guard has passed and before the record is removed; a cascade raising
fails the delete loudly.
"""

from __future__ import annotations

from tai42_contract.tools import ToolDeleteCascade

from tai42_skeleton.tools.provider_registry import ProviderRegistry


class ToolDeleteCascadeRegistry(ProviderRegistry[ToolDeleteCascade]):
    """The process-wide registry of preset-delete cascades."""

    noun = "delete cascade"
