"""The acting caller's view of the consumers that bind a state."""

from __future__ import annotations

from collections.abc import Sequence

from tai42_contract.states.models import ConsumerRow

from tai42_skeleton.app import instance
from tai42_skeleton.operations.caller_view import CallerView, NamedRecord, WithheldRecords, caller_view


def _record_of(row: ConsumerRow) -> NamedRecord | None:
    if row.owned_kind is None or row.name is None:
        return None
    feature = instance.app.ownership.registration(row.owned_kind).kind.feature
    return NamedRecord(kind=row.kind, tag=feature, name=row.name, owned_kind=row.owned_kind)


def _count_row(withheld: WithheldRecords) -> ConsumerRow:
    return ConsumerRow(kind=withheld.kind, detail=withheld.text, withheld=withheld.count)


async def consumers_view(rows: Sequence[ConsumerRow]) -> CallerView[ConsumerRow]:
    """``rows`` as the acting caller may read them: the owned records it may not open are a count per kind."""
    return await caller_view(rows, record_of=_record_of, count_row=_count_row)


def consumer_label(row: ConsumerRow) -> str:
    """``row`` in a sentence: its kind and name, or its kind and how many are withheld."""
    if row.withheld is not None:
        return f"{row.kind}: {row.detail}"
    return row.kind if row.name is None else f"{row.kind}:{row.name}"
