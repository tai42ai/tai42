"""The names a custom connector's kept tools are served under, their branches' among them."""

from __future__ import annotations

from typing import Any

from psycopg import AsyncConnection
from tai42_contract.connectors.types import CustomConnectorRecord

from tai42_skeleton.app import instance
from tai42_skeleton.connectors.custom.record import served_tool_names
from tai42_skeleton.connectors.store.listing_store import read_connector_listings


async def kept_tool_names(record: CustomConnectorRecord, *, conn: AsyncConnection[Any] | None = None) -> list[str]:
    """The served name of each of ``record``'s kept tools, each followed by the extension branches bound off it."""
    listings = await read_connector_listings(record.connector_id, conn=conn)
    tools = instance.app.tools
    return [
        name for served in served_tool_names(record.name, listings) for name in (served, *tools.branches_of(served))
    ]


__all__ = ["kept_tool_names"]
