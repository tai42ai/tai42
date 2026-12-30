"""A code tool's record for the tests of its type and its launch."""

from __future__ import annotations

from typing import Any

from tai42_contract.connectors.types import CustomConnectorRecord

from ..connectors.custom._records import custom_record

CODE = "def shout(text: str) -> str:\n    return text.upper()\n"


def code_record(*, credential: dict[str, Any] | None = None, **definition: Any) -> CustomConnectorRecord:
    """Alice's code tool ``shouts`` over :data:`CODE`, ``definition`` over its fields."""
    return custom_record(
        connector_id="shouts_0a1b2c3d",
        name="shouts",
        display_name="Shouts",
        type="code-python",
        definition={"code": CODE, **definition},
        credential=credential or {"kind": "none"},
    )
