"""The tools a preset holds."""

from __future__ import annotations

from collections.abc import Collection
from typing import TYPE_CHECKING

from tai42_contract.presets import PresetBody

from tai42_skeleton.tools.held_names import with_origins

if TYPE_CHECKING:
    from tai42_skeleton.operations.reference_check import RegistryReference


def preset_tools(body: PresetBody, references: Collection[RegistryReference]) -> frozenset[str]:
    """The tool names a preset of ``body`` holds: its base, and the tools among its ``references``."""
    composed = {ref.name for ref in references if ref.registry == "tool"}
    return with_origins({body.base_tool, *composed})


__all__ = ["preset_tools"]
