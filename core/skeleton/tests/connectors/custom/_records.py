"""A custom connector's record for the tests of its row and its store."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from tai42_contract.connectors.types import CustomConnectorRecord

AT = datetime(2026, 1, 1, tzinfo=UTC)


def custom_record(**fields: Any) -> CustomConnectorRecord:
    """The connector ``relay`` of alice, by command with one secret field, ``fields`` over it."""
    return CustomConnectorRecord.model_validate(
        {
            "owner": "alice",
            "connector_id": "relay_0a1b2c3d",
            "name": "relay",
            "display_name": "Relay",
            "type": "mcp-command",
            "definition": {"command": "uvx", "args": ["relay-server"], "env": {"REGION": "eu", "LOG": "info"}},
            "credential": {"kind": "form", "fields": [{"name": "API_KEY", "label": "Key"}]},
            "created_at": AT,
            "updated_at": AT,
            **fields,
        }
    )
