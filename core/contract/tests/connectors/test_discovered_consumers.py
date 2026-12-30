"""The connector block's consumers: the manifest's installed connectors and a plugin item."""

from __future__ import annotations

from typing import Any

import pytest

from tai42_contract.manifest import Manifest
from tai42_contract.plugins import PluginItem, PluginItemKind

_DISCOVERED: dict[str, Any] = {
    "id": "remote",
    "category": "other",
    "ways": [{"id": "signin", "label": "Sign in", "credential": {"kind": "oauth", "oauth": {}}}],
    "sub_services": {
        "tools": {
            "id": "tools",
            "display_name": "Tools",
            "mcp_server": {"type": "http", "url": "https://mcp.example.invalid/mcp"},
        }
    },
}


def _entry(**overrides: object) -> dict[str, object]:
    entry: dict[str, object] = {
        "item": "remote",
        "plugin": "remote-tools",
        "display_name": "Remote",
        "connector": _DISCOVERED,
    }
    entry.update(overrides)
    return entry


def test_the_manifest_lists_an_installed_connector():
    manifest = Manifest.model_validate({"connectors": [_entry()]})
    assert manifest.connectors[0].connector.is_discovered
    assert manifest.connectors[0].cardinality == "one"
    assert manifest.model_dump(mode="json")["connectors"][0]["icon_url"] is None


def test_the_manifest_refuses_two_entries_of_one_connector():
    with pytest.raises(ValueError, match="duplicate connector id 'remote'"):
        Manifest.model_validate({"connectors": [_entry(), _entry(item="other")]})


def test_an_installed_connector_without_a_way_is_refused_naming_its_item():
    with pytest.raises(ValueError, match="plugin item remote: connector remote declares no way"):
        Manifest.model_validate({"connectors": [_entry(connector={**_DISCOVERED, "ways": []})]})


def test_an_mcp_server_item_ships_a_discovered_connector_and_serves_its_sub_services():
    item = PluginItem.model_validate(
        {"kind": PluginItemKind.MCP_SERVER, "name": "remote", "connector": _DISCOVERED, "description": "A server."}
    )
    assert item.connector is not None
    assert item.connector.is_discovered
    assert item.mcp is None
