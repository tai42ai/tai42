"""The preset as a kind of place: the presets that take a file with their lines, and the write of the lines alone."""

from __future__ import annotations

from collections.abc import Sequence

from tai42_contract.media_formats import ConversionLine
from tai42_contract.presets import PRESET_KIND

from tai42_skeleton.app import instance
from tai42_skeleton.media_formats.places import ConversionPlaceKind, ConversionPlaceRecord
from tai42_skeleton.operations.presets.ownership import stored_ownership
from tai42_skeleton.operations.presets.reach import presets_read_in_reach
from tai42_skeleton.operations.presets.read import list_presets
from tai42_skeleton.operations.presets.versions import _save_version_core, save_version
from tai42_skeleton.operations.versioning_gate import require_versioned_store
from tai42_skeleton.presets.version_draft import VersionDraft
from tai42_skeleton.tools.binding.errors import UnknownToolError
from tai42_skeleton.tools.binding.schema import marks_a_file


async def _list_in_reach() -> list[ConversionPlaceRecord]:
    """The presets in the caller's reach that take a file, with their active versions' lines."""
    return [
        ConversionPlaceRecord(name=name, ownership=preset.ownership, conversions=preset.body.conversions, target=None)
        for name, preset in (await presets_read_in_reach()).items()
        if await _takes_a_file(name)
    ]


async def _takes_a_file(name: str) -> bool:
    """Whether the schema the live preset ``name`` presents to its caller marks a file.

    A conflicted preset is bound as no tool, so it takes none; the tool under its name may be another's.
    """
    if not instance.app.preset_manager.is_registered(name):
        return False
    try:
        tool = await instance.app.tools.get_tool(name)
    except UnknownToolError:
        # Removed since the stored presets were read.
        return False
    return marks_a_file(tool.parameters)


async def _write_lines(name: str, lines: Sequence[ConversionLine]) -> ConversionPlaceRecord:
    """Save a version of preset ``name`` that differs from the active one in its lines alone, as its own save does."""
    require_versioned_store()
    ownership = await stored_ownership(name)
    await _save_version_core(name, VersionDraft(conversions=list(lines)))
    return ConversionPlaceRecord(name=name, ownership=ownership, conversions=lines, target=None)


def preset_place_kind() -> ConversionPlaceKind:
    """The preset's kind of place."""
    return ConversionPlaceKind(
        kind=PRESET_KIND,
        list_operation=list_presets,
        save_operation=save_version,
        save_name_argument="name",
        list_in_reach=_list_in_reach,
        write_lines=_write_lines,
    )


__all__ = ["preset_place_kind"]
