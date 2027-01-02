"""A custom connector as an entry of the connector registry.

The platform's own connector types are registered by the import below, before any record is read by one.
"""

from __future__ import annotations

from tai42_contract.connectors.types import CustomConnectorRecord

import tai42_skeleton.connectors.types  # noqa: F401 - its load registers the platform's connector types
from tai42_skeleton.connectors.custom.validation import validated_declaration
from tai42_skeleton.connectors.providers.registry import ConnectorEntry, CustomSource


def custom_connector_entry(record: CustomConnectorRecord) -> ConnectorEntry:
    """The registry's entry of ``record``; one its type does not read as a connector raises ``ValueError``."""
    return ConnectorEntry(
        descriptor=validated_declaration(record),
        name=record.name,
        source=CustomSource(type=record.type),
        display_name=record.display_name,
        description=record.description,
        icon_url=None,
    )


__all__ = ["custom_connector_entry"]
