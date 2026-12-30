"""The secret arguments of each operation listed here are marked in its tool form, and none of its others is.

The tool form's schema is derived from the operation's FLAT signature, so it is read here as the
platform builds it, via ``_make_tool`` and ``_derive_input_schema``.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import Any

import pytest

from tai42_skeleton.operations.api_keys.keys import create_claim_link
from tai42_skeleton.operations.config import write_env
from tai42_skeleton.operations.connections import reconnect, start_connect
from tai42_skeleton.operations.connector_vendor_app import put_vendor_app
from tai42_skeleton.operations.connectors import create_connector, edit_connector
from tai42_skeleton.operations.decorator import operation_metadata_of
from tai42_skeleton.operations.login import exchange_claim_token, logout
from tai42_skeleton.operations.manifest.secret_env import set_mcp_secret_env
from tai42_skeleton.operations.marketplace import marketplace_install, marketplace_update
from tai42_skeleton.operations.projection import _make_tool
from tai42_skeleton.operations.settings_profiles import put_profile
from tai42_skeleton.operations.setup import setup_deployment
from tai42_skeleton.operations.variables import create_variable, replace_variable
from tai42_skeleton.tools.binding.schema import _derive_input_schema

_MARK = {"format": "password", "writeOnly": True}


def _marked(schema: dict[str, Any], root: dict[str, Any], place: str = "") -> Iterator[str]:
    """The places below ``schema`` that carry the whole mark, a mapping's values and a list's items as ``*``."""
    if "$ref" in schema:
        schema = root["$defs"][schema["$ref"].removeprefix("#/$defs/")]
    if schema.items() >= _MARK.items():
        yield place
    for option in (*schema.get("anyOf", ()), *schema.get("oneOf", ())):
        yield from _marked(option, root, place)
    for name, child in schema.get("properties", {}).items():
        yield from _marked(child, root, f"{place}/{name}")
    if isinstance(values := schema.get("additionalProperties"), dict):
        yield from _marked(values, root, f"{place}/*")
    if isinstance(items := schema.get("items"), dict):
        yield from _marked(items, root, f"{place}/*")


@pytest.mark.parametrize(
    ("operation", "places"),
    [
        (create_variable, ["/value"]),
        (replace_variable, ["/value"]),
        (start_connect, ["/fields/*"]),
        (reconnect, ["/fields/*"]),
        (write_env, ["/env/*"]),
        (put_profile, ["/env/*"]),
        (set_mcp_secret_env, ["/value"]),
        (put_vendor_app, ["/client_secret"]),
        (create_connector, ["/credential/client/client_secret"]),
        (edit_connector, ["/credential/client/client_secret"]),
        (marketplace_install, ["/env/*"]),
        (marketplace_update, ["/env/*"]),
        (create_claim_link, ["/api_key"]),
        (exchange_claim_token, ["/token"]),
        (logout, ["/candidates/*"]),
        (setup_deployment, ["/setup_token", "/login/password"]),
    ],
)
def test_the_tool_form_marks_the_secret_arguments_alone(operation: Callable[..., Any], places: list[str]) -> None:
    schema = _derive_input_schema(_make_tool(operation_metadata_of(operation)))

    assert list(_marked(schema, schema)) == places
