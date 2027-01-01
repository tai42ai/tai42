"""The registry of the kinds of place: the records that hold conversion lines and hand files on.

A kind is registered under its owned kind's key, which is the ``kind`` a place is read and addressed by.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass

from tai42_contract.media_formats import ConversionLine
from tai42_contract.ownership import OwnedKind, OwnedRecord


@dataclass(frozen=True, slots=True)
class ConversionPlaceRecord:
    """One record of a kind of place, with its lines.

    ``ownership`` holds the record's ownership fields. ``target`` is what the place hands its files to,
    ``None`` for a kind that names none.
    """

    name: str
    ownership: OwnedRecord
    conversions: Sequence[ConversionLine]
    target: str | None


@dataclass(frozen=True, slots=True)
class ConversionPlaceKind:
    """A kind of record that holds conversion lines.

    - ``list_operation`` and ``save_operation`` are the kind's own operations, the ``@operation`` functions:
      whoever may call the first sees its places, whoever may call the second for a name may set that place's
      lines. ``save_name_argument`` is the path argument of ``save_operation`` that takes the record's name.
    - ``list_in_reach`` answers the records in the caller's reach that can hand a file on, none where the
      deployment does not serve the kind; any other failure raises.
    - ``write_lines(name, lines)`` writes the lines and nothing else of the record, as its owner's write under
      its owner's lock, and answers the record as written. It raises
      :class:`~tai42_contract.ownership.RecordOutOfReachError` for a record that is not the caller's and for a
      name no record holds, which it never creates, :class:`~tai42_contract.ownership.OwnerEndedError` for an
      owner that has ended, :class:`~tai42_skeleton.operations.errors.ConflictError` where another write of the
      record came first, :class:`~tai42_skeleton.operations.errors.NotSupportedError` where the deployment
      has no store for the kind, :class:`~tai42_skeleton.operations.errors.OperationFailedError` where the write
      failed on the server's side, and :class:`~tai42_contract.errors.CompletionOwedError` where the lines are
      written and a step that follows the write failed. It never runs during a config reload, so it may rebind
      the record. The lines it is handed have passed the check of their form.
    """

    kind: OwnedKind
    list_operation: Callable[..., Awaitable[object]]
    save_operation: Callable[..., Awaitable[object]]
    save_name_argument: str
    list_in_reach: Callable[[], Awaitable[Sequence[ConversionPlaceRecord]]]
    write_lines: Callable[[str, Sequence[ConversionLine]], Awaitable[ConversionPlaceRecord]]


_KINDS: dict[str, ConversionPlaceKind] = {}


def register_conversion_place_kind(place_kind: ConversionPlaceKind) -> None:
    """Register ``place_kind`` under its owned kind's key, replacing one registered under it."""
    _KINDS[place_kind.kind.key] = place_kind


def conversion_place_kinds() -> tuple[ConversionPlaceKind, ...]:
    """Every registered kind of place, in the order they were first registered."""
    return tuple(_KINDS.values())


def conversion_place_kind(key: str) -> ConversionPlaceKind | None:
    """The kind of place registered under ``key``, ``None`` where there is none."""
    return _KINDS.get(key)


__all__ = [
    "ConversionPlaceKind",
    "ConversionPlaceRecord",
    "conversion_place_kind",
    "conversion_place_kinds",
    "register_conversion_place_kind",
]
