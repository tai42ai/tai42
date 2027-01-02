"""The delete of a custom connector, its owner's act."""

from __future__ import annotations

from tai42_contract.connectors.types import CUSTOM_CONNECTOR_KIND
from tai42_contract.ownership import OwnershipAct

from tai42_skeleton.connectors.custom.ownership import stored_connector
from tai42_skeleton.connectors.custom.removal import _remove, _settle
from tai42_skeleton.ownership.owner_write import owners_write


async def delete_connector(connector_id: str) -> int:
    """Delete the custom connector ``connector_id``, its owner's act; returns how many connections it ended."""
    async with owners_write(
        CUSTOM_CONNECTOR_KIND,
        connector_id,
        OwnershipAct.DELETE,
        read=lambda: stored_connector(connector_id),
    ) as record:
        ending, ended = await _remove(record)
    return await _settle(ending, ended)


__all__ = ["delete_connector"]
