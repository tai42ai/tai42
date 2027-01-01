"""The acting caller's view of rows that name records: what the caller may not open is a count, never a name.

One shaping for every answer that lists what holds or uses a thing. A row is withheld when the
caller's role may not read the feature tag its record's doors sit under, or when the record is of an
owned kind and outside the caller's reach. A row that names no record is shown as it is.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import NamedTuple

from tai42_skeleton.access_control.feature_reach import readable_feature_tags
from tai42_skeleton.operations.record_reach import names_in_reach

_BY_ROLE = "not readable with your role"
_BY_REACH = "you may not read"


class NamedRecord(NamedTuple):
    """The record a row names: the row's kind, the record's feature tag and name, and its owned kind's key."""

    kind: str
    tag: str
    name: str
    owned_kind: str | None


@dataclass(frozen=True)
class WithheldRecords:
    """The withheld rows of one kind under one tag: how many, and ``text``, the count and why they are withheld."""

    kind: str
    tag: str
    count: int
    text: str


@dataclass(frozen=True)
class CallerView[R]:
    """The rows as the acting caller may read them.

    ``rows``: each row the caller may read as it is; the others of one ``(kind, tag)`` collapsed, at
    the first one's place, into one count row. ``withheld_tags``: the tags collapsed because the
    caller's role may not read them, sorted. ``withheld_records``: whether any row was collapsed
    because its record is outside the caller's reach. ``named``: how many rows are shown as they are.
    """

    rows: list[R]
    withheld_tags: list[str]
    withheld_records: bool
    named: int

    def clearing(self, act: str) -> str:
        """``act``, what clears every row, and who can do it for the rows withheld from the caller."""
        parts: list[str] = []
        if self.withheld_tags:
            parts.append(f"someone with access to {_quoted(self.withheld_tags)}")
        if self.withheld_records:
            parts.append("their owners")
        if not parts:
            return act
        who = " or ".join(parts)
        return f"{act}; the others need {who}" if self.named else f"ask {who} to {act}"


def _quoted(tags: Sequence[str]) -> str:
    quoted = [repr(tag) for tag in tags]
    return quoted[0] if len(quoted) == 1 else f"{', '.join(quoted[:-1])} and {quoted[-1]}"


async def _records_read(records: Sequence[NamedRecord], readable: frozenset[str]) -> set[tuple[str, str]]:
    """The ``(owned kind, name)`` of each owned record the caller reads among ``records`` under a readable tag."""
    asked: dict[str, set[str]] = {}
    for record in records:
        if record.owned_kind is not None and record.tag in readable:
            asked.setdefault(record.owned_kind, set()).add(record.name)
    return {
        (owned_kind, name) for owned_kind, names in asked.items() for name in await names_in_reach(owned_kind, names)
    }


async def caller_view[R](
    rows: Sequence[R], *, record_of: Callable[[R], NamedRecord | None], count_row: Callable[[WithheldRecords], R]
) -> CallerView[R]:
    """The acting caller's view of ``rows``.

    ``record_of`` answers the record a row names (``None``: it names none); ``count_row`` builds the
    row that stands for the withheld ones of one kind.
    """
    return (await caller_views([rows], record_of=record_of, count_row=count_row))[0]


async def caller_views[R](
    lists: Sequence[Sequence[R]],
    *,
    record_of: Callable[[R], NamedRecord | None],
    count_row: Callable[[WithheldRecords], R],
) -> list[CallerView[R]]:
    """:func:`caller_view` of each of ``lists``, in their order; the role and the records are read once for all."""
    placed = [[(row, record_of(row)) for row in rows] for rows in lists]
    records = [record for rows in placed for _row, record in rows if record is not None]
    readable = await readable_feature_tags({record.tag for record in records})
    read = await _records_read(records, readable)
    return [_view_of(rows, readable, read, count_row) for rows in placed]


def _view_of[R](
    placed: Sequence[tuple[R, NamedRecord | None]],
    readable: frozenset[str],
    read: set[tuple[str, str]],
    count_row: Callable[[WithheldRecords], R],
) -> CallerView[R]:
    """The rows, each with the record it names, as a caller reading the tags ``readable`` and the records ``read``."""

    def withheld(record: NamedRecord) -> bool:
        return record.tag not in readable or (
            record.owned_kind is not None and (record.owned_kind, record.name) not in read
        )

    counts = Counter((record.kind, record.tag) for _row, record in placed if record is not None and withheld(record))
    view: list[R] = []
    counted: set[tuple[str, str]] = set()
    for row, record in placed:
        if record is None or not withheld(record):
            view.append(row)
            continue
        key = (record.kind, record.tag)
        if key not in counted:
            counted.add(key)
            why = _BY_ROLE if record.tag not in readable else _BY_REACH
            view.append(count_row(WithheldRecords(record.kind, record.tag, counts[key], f"{counts[key]} {why}")))
    return CallerView(
        rows=view,
        withheld_tags=sorted({tag for _kind, tag in counts if tag not in readable}),
        withheld_records=any(tag in readable for _kind, tag in counts),
        named=len(placed) - counts.total(),
    )
