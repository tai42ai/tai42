"""Whose reach a custom connector is in: the ownership check over the stored records' ownership fields."""

from __future__ import annotations

from collections.abc import Collection

from tai42_contract.ownership import OwnedRecord, OwnershipAct, RecordDisabledError, RecordOutOfReachError

from tai42_skeleton.connectors.custom.store import custom_connectors_ownership
from tai42_skeleton.ownership.check import check_principal_act, records_permitting_principal


async def permitted_connectors(
    principal: str | None, act: OwnershipAct, *, records: Collection[tuple[str, OwnedRecord]] | None = None
) -> set[str]:
    """The ids of the stored custom connectors ``principal`` may do ``act`` on.

    Where no principal acts they are the whole list, less the disabled ones for a use. ``records`` are
    the stored ones asked of, by id, where the caller has read them; without it every one's ownership is read.
    """
    owned: Collection[tuple[str, OwnedRecord]] = await custom_connectors_ownership() if records is None else records
    if principal is None:
        return {connector_id for connector_id, each in owned if act is not OwnershipAct.USE or each.enabled}
    permitted = await records_permitting_principal(principal, owned, act)
    return {connector_id for connector_id, _ownership in permitted}


async def disabled_connectors(
    connector_ids: Collection[str], principal: str | None, act: OwnershipAct
) -> dict[str, RecordDisabledError]:
    """Those of ``connector_ids`` whose ``act`` is refused ``principal`` as disabled, with that refusal."""
    disabled: dict[str, RecordDisabledError] = {}
    for connector_id, ownership in await custom_connectors_ownership():
        if connector_id not in connector_ids:
            continue
        if principal is None:
            if not ownership.enabled:
                disabled[connector_id] = RecordDisabledError(ownership.ownership_kind, connector_id)
            continue
        try:
            await check_principal_act(principal, ownership, act, name=connector_id)
        except RecordDisabledError as refusal:
            disabled[connector_id] = refusal
        except RecordOutOfReachError:
            continue
    return disabled


__all__ = ["disabled_connectors", "permitted_connectors"]
