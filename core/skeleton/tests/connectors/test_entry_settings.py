"""The values in force for one MCP server: each one its own where set, the installation's where not."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from tai42_contract.manifest import MCPConfig, TaiMCPConfig
from tai42_kit.settings import registered_settings, reset_all_settings

from tai42_skeleton.connectors.entry_settings import EntrySettings, entry_settings

INSTALLATION = {"call_timeout_seconds": 40.0, "probe_timeout_seconds": 7.0, "schema_max_depth": 9}
OWN = {"call_timeout_seconds": 600.0, "probe_timeout_seconds": 60.0, "schema_max_depth": 80}


@pytest.fixture(autouse=True)
def installation(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("TAI_MCP_CALL_TIMEOUT_SECONDS", "40")
    monkeypatch.setenv("TAI_MCP_MCP_PROBE_TIMEOUT", "7")
    monkeypatch.setenv("TAI_MCP_SCHEMA_MAX_DEPTH", "9")
    reset_all_settings()
    yield
    reset_all_settings()


def _entry(**own: Any) -> TaiMCPConfig:
    return TaiMCPConfig(title="acme", config=MCPConfig(url="https://acme.test/mcp"), **own)


def test_a_server_with_no_entry_or_no_value_of_its_own_has_the_installations() -> None:
    assert entry_settings(None) == EntrySettings(**INSTALLATION)
    assert entry_settings(_entry()) == EntrySettings(**INSTALLATION)


@pytest.mark.parametrize("name", OWN)
def test_a_value_of_its_own_wins_and_leaves_the_others(name: str) -> None:
    assert entry_settings(_entry(**{name: OWN[name]})) == EntrySettings(**{**INSTALLATION, name: OWN[name]})


def test_every_value_of_its_own_wins() -> None:
    assert entry_settings(_entry(**OWN)) == EntrySettings(**OWN)


@pytest.mark.parametrize(
    ("group", "fields"),
    [
        ("MCPDispatchSettings", {"call_timeout_seconds", "schema_max_depth"}),
        ("CoreSettings", {"mcp_probe_timeout"}),
    ],
)
def test_the_settings_a_server_may_set_its_own_of_are_marked(group: str, fields: set[str]) -> None:
    [info] = [info for info in registered_settings() if info.name == group]
    assert {field.name for field in info.fields if field.own_of == "MCP server"} == fields
