"""Who may use a preset as a tool.

A dispatch of a preset, or of one of its extension branches, is a use of the preset; a tool listing
answers the same use over every stored preset.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping

from tai42_contract.ownership import OwnershipAct, RecordDisabledError, RecordOutOfReachError
from tai42_contract.presets import PresetOwnership
from tai42_contract.presets.errors import PresetNotFoundError
from tai42_contract.versioning.models import DocumentRecord

from tai42_skeleton.app import instance
from tai42_skeleton.ownership.check import (
    check_act,
    check_principal_act,
    records_permitting,
    records_permitting_principal,
)
from tai42_skeleton.presets.store import stored_preset_ownership
from tai42_skeleton.tools.binding.errors import UnreachedToolError
from tai42_skeleton.tools.held_names import HeldNames


async def assert_dispatch_usable(tool_name: str) -> None:
    """A dispatch naming ``tool_name`` is a use of the preset it is or derives from, asked of the one check.

    It is asked of the owner of the innermost record in flight that holds the name, of the caller where
    none does. A dispatch of one of a preset's extension branches is a use of the preset; a name that is
    no preset and no branch of one asks nothing. Raises
    :class:`~tai42_skeleton.tools.binding.errors.UnreachedToolError` for a preset that is disabled, out of
    that reach, or bound from another record than the stored one.
    """
    preset = instance.app.preset_manager.preset_origin(tool_name)
    if preset is None:
        return
    owner = await HeldNames.in_flight().owner_holding(tool_name)
    try:
        record = await instance.app.presets.store.get_preset(preset)
        ownership = stored_preset_ownership(record)
        if owner is None:
            await check_act(ownership, OwnershipAct.USE, name=preset)
        else:
            await check_principal_act(owner, ownership, OwnershipAct.USE, name=preset)
    except (PresetNotFoundError, RecordDisabledError, RecordOutOfReachError) as exc:
        raise UnreachedToolError(tool_name) from exc
    if not _bound_from(record):
        raise UnreachedToolError(tool_name)


def _bound_from(record: DocumentRecord) -> bool:
    """Whether the preset bound under ``record``'s name was bound from ``record``, or none is bound under it."""
    presets = instance.app.preset_manager
    return not presets.is_registered(record.name) or presets.bound_record_id(record.name) == record.id


async def usable_preset_names() -> set[str]:
    """The names of every preset the acting principal may use, as :func:`assert_dispatch_usable` decides a use."""
    return (await usable_presets_by({None}))[None]


class PresetUses:
    """Who may use each stored preset, over one store read; a principal's presets are found once."""

    def __init__(self, ownership: Mapping[str, PresetOwnership]) -> None:
        """Over ``ownership``, the record of each preset that may be used, by name."""
        self.ownership = ownership
        self._usable: dict[str | None, set[str]] = {}

    @classmethod
    async def read(cls) -> PresetUses:
        """Over the stored presets, less each this worker binds from another record."""
        records = await instance.app.presets.store.list_presets()
        return cls({record.name: stored_preset_ownership(record) for record in records if _bound_from(record)})

    async def by(self, principal: str | None) -> set[str]:
        """The names of the presets ``principal`` may use, the acting one ``None``."""
        if principal not in self._usable:
            keyed = self.ownership.items()
            if principal is None:
                permitted = await records_permitting(keyed, OwnershipAct.USE)
            else:
                permitted = await records_permitting_principal(principal, keyed, OwnershipAct.USE)
            self._usable[principal] = {name for name, _ in permitted}
        return self._usable[principal]


async def usable_presets_by(principals: Collection[str | None]) -> dict[str | None, set[str]]:
    """The names of the presets each of ``principals`` may use, the acting one ``None``, in one store read."""
    uses = await PresetUses.read()
    return {principal: await uses.by(principal) for principal in principals}


__all__ = [
    "PresetUses",
    "assert_dispatch_usable",
    "usable_preset_names",
    "usable_presets_by",
]
