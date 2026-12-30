"""The stored presets a worker holds without a live tool, each with why: the ``conflicted`` records.

A conflicted record is kept in this worker's memory alone; nothing stored changes with it. One kind is
read from the record's name and needs no entry: a **displaced key**, ``<name>~<n>``, the name a record
stands under once its own name was given to another. The preset-name law refuses every such key, so
no record is created under one and no tool is served under one.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from tai42_contract.presets import PRESET_NAME_PATTERN, PresetBody

_DISPLACED_KEY_RE = re.compile(r"(?P<name>[^~]*)~[1-9][0-9]*")


@dataclass(frozen=True, slots=True)
class PresetRecord:
    """A preset as this worker last read it.

    ``record_id`` is the stored record's identity, ``None`` for a preset bound from no stored record.
    """

    record_id: int | None
    version: int
    body: PresetBody


@dataclass(frozen=True, slots=True)
class Conflict:
    """Why a stored preset has no live tool, and the record as it was read.

    ``displaced_from`` is the preset's name where another tool or preset took it, else ``None``.
    """

    reason: str
    record: PresetRecord
    displaced_from: str | None = None


def displaced_key(name: str, n: int) -> str:
    """The ``n``-th displaced key of ``name``, counted from 1."""
    return f"{name}~{n}"


def displaced_key_name(key: str) -> str | None:
    """The name the displaced key ``key`` was made from, or ``None`` when ``key`` is no displaced key."""
    match = _DISPLACED_KEY_RE.fullmatch(key)
    if match is None or re.fullmatch(PRESET_NAME_PATTERN, match["name"]) is None:
        return None
    return match["name"]


def name_taken(name: str) -> str:
    """The reason of a preset whose name ``name`` another tool or preset took."""
    return f"its name {name!r} is taken"


class ConflictedPresets:
    """The conflicted records of one worker, by preset name."""

    def __init__(self) -> None:
        """Start with none."""
        self._conflicts: dict[str, Conflict] = {}

    def __contains__(self, name: str) -> bool:
        """Whether ``name`` is a conflicted record's: held here, or a displaced key."""
        return name in self._conflicts or displaced_key_name(name) is not None

    def names(self) -> frozenset[str]:
        """The name of every conflicted record held here."""
        return frozenset(self._conflicts)

    def records(self) -> dict[str, PresetRecord]:
        """Every conflicted record held here, by name."""
        return {name: conflict.record for name, conflict in self._conflicts.items()}

    def reason(self, name: str) -> str | None:
        """Why ``name`` is conflicted, or ``None`` when it is not."""
        held = self._conflicts.get(name)
        if held is not None:
            return held.reason
        origin = displaced_key_name(name)
        return None if origin is None else name_taken(origin)

    def displaced_from(self, name: str) -> str | None:
        """The name the record ``name`` lost to another tool or preset, or ``None`` when it lost none."""
        held = self._conflicts.get(name)
        return displaced_key_name(name) if held is None else held.displaced_from

    def hold(self, name: str, reason: str, record: PresetRecord) -> None:
        """Hold ``record``, stored under ``name``, as conflicted for ``reason``."""
        self._conflicts[name] = Conflict(reason, record)

    def hold_displaced(self, name: str, origin: str, record: PresetRecord) -> None:
        """Hold ``record``, stored under ``name``, as displaced: its name ``origin`` is taken."""
        self._conflicts[name] = Conflict(name_taken(origin), record, displaced_from=origin)

    def drop(self, name: str) -> None:
        """Forget the conflict held for ``name``; a no-op when none is."""
        self._conflicts.pop(name, None)

    def clear(self) -> None:
        """Forget every conflict held here."""
        self._conflicts.clear()
