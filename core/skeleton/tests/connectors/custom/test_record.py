"""A custom connector's row holds its record whole, its id carries the name it was created under, and its kept tools'
names follow the name it has."""

from __future__ import annotations

import re
from typing import Any

import mcp.types
from psycopg.types.json import Json
from tai42_contract.connectors.types import CustomConnectorRecord
from tai42_contract.ownership import OwnedRecord

from tai42_skeleton.connectors.custom.record import (
    COLUMNS,
    WRITTEN_COLUMNS,
    new_connector_id,
    record_of,
    row_values,
    served_tool_names,
)
from tai42_skeleton.connectors.store.listing_store import KeptListing

from ._records import AT, custom_record


def _row(record: CustomConnectorRecord) -> dict[str, Any]:
    """``record``'s row as psycopg answers it, its JSON columns parsed."""
    values = {name: value.obj if isinstance(value, Json) else value for name, value in row_values(record).items()}
    return {**values, "created_at": record.created_at, "updated_at": record.updated_at}


def test_a_row_reads_back_as_its_record() -> None:
    record = custom_record(
        visibility="shared",
        shared_with=["bob"],
        enabled=False,
        transferred_by="root",
        transferred_at=AT,
        prepared={"requirements.lock": "relay-server==1.0"},
        sandbox_profile="small",
        session_ttl_seconds=3600,
    )

    row = _row(record)

    assert tuple(row) == COLUMNS
    assert record_of(row) == record


def test_the_ownership_fields_stand_in_one_column() -> None:
    values = row_values(custom_record())

    assert tuple(values) == WRITTEN_COLUMNS
    assert set(values["ownership"].obj) == set(OwnedRecord.model_fields)
    assert not set(values) & set(OwnedRecord.model_fields)


def test_an_id_is_the_name_and_eight_hex_digits_new_at_each_create() -> None:
    first, second = new_connector_id("relay"), new_connector_id("relay")

    assert re.fullmatch(r"relay_[0-9a-f]{8}", first)
    assert first != second


def test_kept_tools_are_served_under_the_connectors_name() -> None:
    tools = [mcp.types.Tool(name=name, inputSchema={}) for name in ("Send-Text", "read")]
    listings = [KeptListing("relay_0a1b2c3d", "relay_0a1b2c3d", tools, AT)]

    assert served_tool_names("relay", listings) == ["relay__send_text", "relay__read"]
    assert served_tool_names("status", listings) == ["status__send_text", "status__read"]
    assert served_tool_names("relay", []) == []
