"""Which named records of an owned kind are in a principal's reach: the acting one's, or a named one's."""

from __future__ import annotations

from collections.abc import Collection

from tai42_contract.ownership import OwnershipAct

from tai42_skeleton.app import instance
from tai42_skeleton.ownership.check import records_in_reach, records_permitting_principal


async def names_in_reach(owned_kind: str, names: Collection[str]) -> set[str]:
    """The names among ``names`` whose ``owned_kind`` record the acting principal reads.

    Decided by :func:`~tai42_skeleton.ownership.check.records_in_reach`; a name with no record is not read.
    """
    if not names:
        return set()
    records = await instance.app.ownership.registration(owned_kind).records_named(names)
    return {name for name, _record in await records_in_reach(records)}


async def principal_names_in_reach(principal: str, owned_kind: str, names: Collection[str]) -> set[str]:
    """The names among ``names`` whose ``owned_kind`` record ``principal`` reads.

    Its own, and the enabled ones shared with it while its role reads the kind's feature; a name with no record is
    not read.
    """
    if not names:
        return set()
    records = await instance.app.ownership.registration(owned_kind).records_named(names)
    return {name for name, _record in await records_permitting_principal(principal, records, OwnershipAct.READ)}
