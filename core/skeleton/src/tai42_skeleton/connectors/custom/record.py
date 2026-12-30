"""A custom connector's record as its row holds it, the id it is given, the names it holds and those it serves."""

from __future__ import annotations

import secrets
from collections.abc import Iterable, Mapping
from typing import Any, ClassVar, Final

from psycopg.types.json import Json
from tai42_contract.connectors.types import (
    CUSTOM_CONNECTOR_KIND,
    ConnectorType,
    CustomConnectorRecord,
    DefinitionFieldKind,
)
from tai42_contract.ownership import OwnedKind, OwnedRecord

from tai42_skeleton.connectors.store.listing_store import KeptListing
from tai42_skeleton.tools.naming import normalized_name

_OWNERSHIP = frozenset(OwnedRecord.model_fields)
_DATES = ("created_at", "updated_at")
_JSON_COLUMNS = ("definition", "credential", "prepared")

#: The columns a write of a record sets: a field each, and its ownership fields together. The database sets the dates.
WRITTEN_COLUMNS: Final = (
    *(name for name in CustomConnectorRecord.model_fields if name not in _OWNERSHIP and name not in _DATES),
    "ownership",
)
#: Every column of the row.
COLUMNS: Final = (*WRITTEN_COLUMNS, *_DATES)


class CustomConnectorOwnership(OwnedRecord):
    """A custom connector's ownership fields, without the rest of its record."""

    ownership_kind: ClassVar[OwnedKind] = CUSTOM_CONNECTOR_KIND


def new_connector_id(name: str) -> str:
    """The id of a connector created under ``name``: ``<name>_<8 hex>``, which stands through every rename."""
    return f"{name}_{secrets.token_hex(4)}"


def row_values(record: CustomConnectorRecord) -> dict[str, Any]:
    """The value of each of :data:`WRITTEN_COLUMNS` for ``record``."""
    body = record.model_dump(mode="json")
    values = {name: Json(body[name]) if name in _JSON_COLUMNS else body[name] for name in WRITTEN_COLUMNS[:-1]}
    return {**values, "ownership": Json({name: body[name] for name in OwnedRecord.model_fields})}


def record_of(row: Mapping[str, Any]) -> CustomConnectorRecord:
    """The record of ``row``, its columns by name."""
    fields = dict(row)
    return CustomConnectorRecord.model_validate({**fields.pop("ownership"), **fields})


def names_by_field(
    record: CustomConnectorRecord, connector_type: ConnectorType, kind: DefinitionFieldKind
) -> list[tuple[str, str]]:
    """Each name ``record`` holds in the definition fields of ``kind``, after the field that holds it."""
    fields = [field.field for field in connector_type.definition if field.kind == kind]
    return [(field, name) for field in fields for name in record.definition.get(field, [])]


def names_held(record: CustomConnectorRecord, connector_type: ConnectorType, kind: DefinitionFieldKind) -> list[str]:
    """Each name ``record`` holds in the definition fields of ``kind``, once."""
    return list(dict.fromkeys(name for _, name in names_by_field(record, connector_type, kind)))


def served_tool_names(name: str, listings: Iterable[KeptListing]) -> list[str]:
    """The names the tools of a custom connector's kept ``listings`` are served under while it is called ``name``.

    One per tool, in the listings' order whatever ``name`` is, a tool whose name is too long to bind among them.
    """
    return [normalized_name(name, tool.name) for kept in listings for tool in kept.tools]


__all__ = [
    "COLUMNS",
    "WRITTEN_COLUMNS",
    "CustomConnectorOwnership",
    "names_by_field",
    "names_held",
    "new_connector_id",
    "record_of",
    "row_values",
    "served_tool_names",
]
