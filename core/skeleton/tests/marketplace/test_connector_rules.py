"""The install's connector declaration rule: a ``uses_connector`` names a connector an installed item ships."""

from __future__ import annotations

import pytest

from tai42_skeleton.marketplace.connector_rules import refuse_connector_declarations
from tai42_skeleton.marketplace.errors import ConnectorDeclarationError

from ._specs import connector_item, make_spec, mcp_server_item, tool_item


def _using(connector_id: str) -> dict:
    return {**tool_item(), "uses_connector": connector_id}


def _installed(connector_id: str) -> dict:
    return {"connectors": [{"connector": {"id": connector_id}}]}


def test_a_uses_connector_naming_no_installed_connector_is_refused() -> None:
    spec = make_spec(provides=[_using("acme")])
    with pytest.raises(
        ConnectorDeclarationError,
        match="plugin item gen-uuid: uses_connector acme names no connector an installed item ships",
    ):
        refuse_connector_declarations(spec, _installed("other"))


def test_a_uses_connector_naming_an_installed_connector_is_admitted() -> None:
    refuse_connector_declarations(make_spec(provides=[_using("acme")]), _installed("acme"))


def test_a_uses_connector_naming_one_the_same_plugin_ships_is_admitted() -> None:
    using = {**mcp_server_item(), "uses_connector": "acme"}
    spec = make_spec(package=None, contract=None, provides=[connector_item("acme"), using])
    refuse_connector_declarations(spec, {})
