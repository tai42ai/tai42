"""Which named records of an owned kind are in the acting principal's reach."""

from __future__ import annotations

from collections.abc import Collection

from tai42_skeleton.app import instance
from tai42_skeleton.ownership import records_in_reach


async def names_in_reach(owned_kind: str, feature: str, names: Collection[str]) -> set[str]:
    """The names among ``names`` whose ``owned_kind`` record the acting principal reads under ``feature``.

    Decided by :func:`~tai42_skeleton.ownership.records_in_reach`; a name with no record is not read.
    """
    if not names:
        return set()
    records = await instance.app.ownership.registration(owned_kind).records_named(names)
    return {name for name, _record in await records_in_reach(records, feature=feature)}
