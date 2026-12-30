"""The preset as an owned kind: its kind and the ownership record every preset document carries."""

from __future__ import annotations

from typing import ClassVar, Final

from tai42_contract.ownership import KindNoun, OwnedKind, OwnedRecord, OwnershipLevel

#: The preset kind, a team thing.
PRESET_KIND: Final = OwnedKind(
    level=OwnershipLevel.TEAM, key="presets", feature="presets", noun=KindNoun(one="preset", many="presets")
)


class PresetOwnership(OwnedRecord):
    """A preset's ownership fields: one record per preset, shared by every version, never fired by itself.

    ``seeded_as`` is the name of the declared seed whose create wrote the record; ``None`` on every
    other record. A preset is a module's own while it still stands under that name.
    """

    ownership_kind: ClassVar[OwnedKind] = PRESET_KIND

    seeded_as: str | None = None


__all__ = ["PRESET_KIND", "PresetOwnership"]
