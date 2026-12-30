"""A connector way's ``hosts``: the install's refusals of an entry over a key that is not a non-secret field of the
way, or on the connector of an item that is no agent kind, and an entry's expansion over a connection's values."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from typing import Any

import pytest
from pydantic import ValidationError

from tai42_contract.connectors import ConnectorDescriptor, HostByValue, WayHost, expand_way_hosts
from tai42_contract.connectors.providers import connector_ways_refusal
from tai42_contract.plugins import PluginItem

_FIELDS: list[dict[str, Any]] = [
    {"key": "region", "label": "Region", "target": "env"},
    {"key": "base_url", "label": "Base URL", "target": "env", "required": False},
    {"key": "token", "label": "Token", "target": "env", "secret": True},
]


def _connector(hosts: list[Any]) -> ConnectorDescriptor:
    return ConnectorDescriptor.model_validate(
        {
            "id": "neutral",
            "ways": [
                {"id": "keyed", "label": "Key", "credential": {"kind": "form", "fields": _FIELDS}, "hosts": hosts}
            ],
        }
    )


def _refusal(key: str) -> str:
    return (
        f"plugin item neutral-kind: connector neutral way keyed hosts name {key}, "
        "which is not a non-secret field of the way"
    )


@pytest.mark.parametrize(
    ("hosts", "key"),
    [
        (["api.{token}.example.test"], "token"),
        (["api.{zone}.example.test"], "zone"),
        ([{"field": "token", "hosts": {"a": "a.example.test"}, "otherwise": "b.example.test"}], "token"),
        ([{"field": "zone", "hosts": {"a": "a.example.test"}, "otherwise": "b.example.test"}], "zone"),
        ([{"field": "region", "hosts": {"a": "{token}.example.test"}, "otherwise": "b.example.test"}], "token"),
        ([{"field": "region", "hosts": {"a": "a.example.test"}, "otherwise": "{zone}.example.test"}], "zone"),
    ],
)
def test_an_entry_naming_a_secret_field_or_a_key_the_way_lacks_is_refused_at_install(
    hosts: list[Any], key: str
) -> None:
    assert connector_ways_refusal("plugin item neutral-kind", _connector(hosts)) == _refusal(key)
    with pytest.raises(ValidationError, match=_refusal(key)):
        PluginItem.model_validate(
            {
                "kind": "agent-kind",
                "name": "neutral-kind",
                "module": "neutral.kind",
                "description": "d",
                "connector": _connector(hosts).model_dump(),
            }
        )


def test_entries_over_the_way_s_non_secret_fields_install_on_an_agent_kind() -> None:
    hosts: list[Any] = [
        "api.{region}.example.test",
        "{base_url}",
        {"field": "region", "hosts": {}, "otherwise": "x.example.test"},
    ]
    item = PluginItem.model_validate(
        {
            "kind": "agent-kind",
            "name": "neutral-kind",
            "module": "neutral.kind",
            "description": "d",
            "connector": _connector(hosts).model_dump(),
        }
    )
    assert item.connector is not None
    assert len(item.connector.ways[0].hosts) == 3


def test_hosts_on_the_connector_of_an_item_that_is_no_agent_kind_are_refused_at_install() -> None:
    with pytest.raises(
        ValidationError,
        match="plugin item neutral-tool: connector neutral way keyed declares hosts, "
        "which only an agent kind's sign-in connector declares",
    ):
        PluginItem.model_validate(
            {
                "kind": "tool",
                "name": "neutral-tool",
                "module": "neutral.tool",
                "description": "d",
                "connector": _connector(["api.{region}.example.test"]).model_dump(),
            }
        )


@pytest.mark.parametrize(
    "template", ["", "api.{}.example.test", "api.{region.example.test", "api.region}.example.test"]
)
def test_a_template_that_names_no_field_cleanly_is_refused(template: str) -> None:
    with pytest.raises(ValidationError, match="host template"):
        _connector([template])
    with pytest.raises(ValidationError, match="host template"):
        HostByValue(field="region", hosts={"a": template}, otherwise="x.example.test")


class _NoSecretRead(Mapping[str, str]):
    """A connection's values whose secret field raises when read."""

    def __init__(self, values: dict[str, str]) -> None:
        self._values = values

    def __getitem__(self, key: str) -> str:
        if key == "token":
            raise AssertionError("a secret field was read")
        return self._values[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)


_BY_TIER = HostByValue(field="tier", hosts={"team": "team.{region}.example.test"}, otherwise="solo.example.test")


@pytest.mark.parametrize(
    ("entries", "values", "names"),
    [
        (["api.{region}.example.test"], {"region": "eu"}, ["api.eu.example.test"]),
        (["{region}-{zone}.example.test"], {"region": "eu", "zone": "a"}, ["eu-a.example.test"]),
        (["{base_url}"], {"base_url": "https://gw.example.test:8443/v1"}, ["gw.example.test"]),
        (["{base_url}.mirror.test"], {"base_url": "https://gw.example.test"}, ["gw.example.test.mirror.test"]),
        ([_BY_TIER], {"tier": "team", "region": "eu"}, ["team.eu.example.test"]),
        ([_BY_TIER], {"tier": "pro", "region": "eu"}, ["solo.example.test"]),
        (["api.{region}.example.test"], {}, []),
        (["api.{region}.example.test"], {"region": ""}, []),
        ([_BY_TIER], {"region": "eu"}, []),
        ([_BY_TIER], {"tier": "team"}, []),
        (["api.{region}.example.test", "{base_url}", _BY_TIER], {"region": "eu"}, ["api.eu.example.test"]),
    ],
)
def test_an_entry_expands_over_the_connection_s_values(
    entries: list[WayHost], values: dict[str, str], names: list[str]
) -> None:
    assert expand_way_hosts(entries, _NoSecretRead({**values, "token": "s3cret"})) == names


def test_a_value_holding_braces_is_substituted_once() -> None:
    assert expand_way_hosts(["{region}.example.test"], {"region": "{zone}", "zone": "a"}) == ["{zone}.example.test"]
