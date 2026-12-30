"""A custom connector's declaration is validated against its type, each refusal naming the connector."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from tai42_contract.connectors import types as contract_types
from tai42_contract.connectors.providers import ConnectorDescriptor, ConnectorWay, WayCredential
from tai42_contract.connectors.types import ConnectorType, CustomConnectorRecord, register_connector_type

from tai42_skeleton.connectors.custom.validation import (
    check_credential_kind,
    check_definition,
    declared_type,
    validated_declaration,
)
from tai42_skeleton.connectors.types import MCP_COMMAND, MCP_URL

_AT = datetime(2026, 1, 1, tzinfo=UTC)
_URL = "https://relay.example/mcp"
_BY_URL = {"type": "mcp-url", "definition": {"url": _URL}}
_BY_COMMAND = {"type": "mcp-command", "definition": {"command": "uvx"}}


def _record(**fields: Any) -> CustomConnectorRecord:
    return CustomConnectorRecord.model_validate(
        {
            "owner": "alice",
            "connector_id": "relay_0a1b2c3d",
            "name": "relay",
            "display_name": "Relay",
            "credential": {"kind": "none"},
            "created_at": _AT,
            "updated_at": _AT,
            **fields,
        }
    )


def _form(*fields: dict[str, Any]) -> dict[str, Any]:
    return {"kind": "form", "fields": [{"label": "Key", **field} for field in fields]}


def _refusal(act: Callable[[], object]) -> str:
    with pytest.raises(ValueError, match=r"^connector relay: ") as info:
        act()
    return str(info.value).removeprefix("connector relay: ")


def _type(kind: str = "text", *, required: bool = False, **fields: Any) -> ConnectorType:
    def compiled(record: CustomConnectorRecord) -> ConnectorDescriptor:
        return ConnectorDescriptor(id=record.connector_id)

    return ConnectorType.model_validate(
        {
            "id": "sample",
            "label": "Sample",
            "description": "A sample type.",
            "launch": "sandbox",
            "definition": [{"field": "a", "label": "A", "kind": kind, "required": required}],
            "credential": {"kinds": ["none"]},
            "compile": compiled,
            **fields,
        }
    )


@pytest.mark.parametrize(
    "fields",
    [
        _BY_URL,
        {"type": "mcp-url", "definition": {"url": "http://localhost:8000/mcp", "headers": {"X-Team": "blue"}}},
        {**_BY_URL, "credential": _form({"name": "Authorization", "prefix": "Bearer "})},
        {"type": "mcp-command", "definition": {"command": "npx", "args": ["-y", "relay"], "env": {"MODE": ""}}},
        {**_BY_COMMAND, "sandbox_profile": "small", "credential": _form({"name": "RELAY_KEY"})},
    ],
)
def test_a_sound_record_is_answered_as_what_it_compiles_to(fields: dict[str, Any]):
    record = _record(**fields)
    assert validated_declaration(record) == declared_type("relay", record.type).compile(record)


@pytest.mark.parametrize("by", [_BY_URL, _BY_COMMAND, {"type": "sample", "definition": {}}])
def test_a_record_s_session_life_is_laid_on_whatever_its_type_compiles_to(
    monkeypatch: pytest.MonkeyPatch, by: dict[str, Any]
):
    def compiled(record: CustomConnectorRecord) -> ConnectorDescriptor:
        way = ConnectorWay(id="connect", label="Connect", credential=WayCredential(kind="none"))
        return ConnectorDescriptor(id=record.connector_id, ways=[way], session_ttl=timedelta(days=2))

    monkeypatch.setitem(contract_types._CONNECTOR_TYPES, "sample", _type(compile=compiled))
    unset = validated_declaration(_record(**by))
    assert unset.session_ttl == (timedelta(days=2) if by["type"] == "sample" else None)
    own = validated_declaration(_record(**by, session_ttl_seconds=3600))
    assert own == unset.model_copy(update={"session_ttl": timedelta(hours=1)})


def test_a_session_life_longer_than_a_duration_holds_is_refused():
    refusal = _refusal(lambda: validated_declaration(_record(**_BY_URL, session_ttl_seconds=10**14)))
    assert refusal == "durations may not exceed 999,999,999 days"


def test_a_type_nobody_registered_is_refused_naming_those_that_are(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(contract_types, "_CONNECTOR_TYPES", {"mcp-url": MCP_URL, "mcp-command": MCP_COMMAND})
    refusal = "type by-post is not a registered type: mcp-url, mcp-command"
    assert _refusal(lambda: declared_type("relay", "by-post")) == refusal
    assert _refusal(lambda: validated_declaration(_record(type="by-post", definition={}))) == refusal


@pytest.mark.parametrize(
    ("fields", "refusal"),
    [
        ({**_BY_URL, "sandbox_profile": "small"}, "sandbox_profile is not a field of type mcp-url"),
        (
            {**_BY_COMMAND, "runs_as": "key-1", "runs_as_fingerprint": "f"},
            "runs_as is not a field of type mcp-command",
        ),
        (
            {**_BY_URL, "category": "misc"},
            "category misc is not one of: communication, productivity, dev-tools, data, ai-ml, other",
        ),
    ],
)
def test_a_field_the_type_does_not_have_is_refused(fields: dict[str, Any], refusal: str):
    assert _refusal(lambda: validated_declaration(_record(**fields))) == refusal


def test_a_type_that_runs_as_a_key_takes_one(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(contract_types, "_CONNECTOR_TYPES", {})
    register_connector_type(MCP_COMMAND.model_copy(update={"id": "sample", "runs_as": "optional"}))
    record = _record(type="sample", definition={"command": "uvx"}, runs_as="key-1", runs_as_fingerprint="f")
    assert validated_declaration(record).id == record.connector_id


@pytest.mark.parametrize(
    ("connector_type", "definition", "refusal"),
    [
        (MCP_URL, {}, "url is required"),
        (MCP_URL, {"url": ""}, "url is required"),
        (MCP_URL, {"url": _URL, "timeout": 5}, "timeout is not a field of type mcp-url"),
        (MCP_URL, {"url": "relay.example/mcp"}, "url must be an https URL (http for a loopback host)"),
        (MCP_URL, {"url": "http://relay.example/mcp"}, "url must be an https URL (http for a loopback host)"),
        (MCP_URL, {"url": 5}, "url must be an https URL (http for a loopback host)"),
        (MCP_URL, {"url": "https://a:b@relay.example"}, "url must include a host and no embedded credentials"),
        (MCP_URL, {"url": _URL, "headers": ["X-Team"]}, "headers must be texts by name"),
        (MCP_URL, {"url": _URL, "headers": {"X-Team": 5}}, "headers must be texts by name"),
        (MCP_COMMAND, {"args": ["relay"]}, "command is required"),
        (MCP_COMMAND, {"command": ["uvx"]}, "command must be a text"),
        (MCP_COMMAND, {"command": "uvx\nrelay"}, "command must be a single line with no control characters"),
        (MCP_COMMAND, {"command": "uvx", "args": "relay"}, "args must be a list of lines with no control characters"),
        (
            MCP_COMMAND,
            {"command": "uvx", "args": ["one\ntwo"]},
            "args must be a list of lines with no control characters",
        ),
    ],
)
def test_a_definition_names_the_field_it_is_refused_for(
    connector_type: ConnectorType, definition: dict[str, Any], refusal: str
):
    assert _refusal(lambda: check_definition("relay", connector_type, definition)) == refusal
    record = _record(type=connector_type.id, definition=definition)
    assert _refusal(lambda: validated_declaration(record)) == refusal


@pytest.mark.parametrize(
    ("kind", "sound", "other"),
    [
        ("text", "", None),
        ("code", "one\ntwo\n", ["one"]),
        ("lines", [], ""),
        ("pairs", {}, ""),
        ("connectors", ["relay_0a1b2c3d"], "relay_0a1b2c3d"),
        ("variables", ["REGION"], {"REGION": "north"}),
    ],
)
def test_every_kind_of_field_takes_its_own_value_alone(kind: str, sound: object, other: object):
    connector_type = _type(kind)
    check_definition("relay", connector_type, {})
    check_definition("relay", connector_type, {"a": sound})
    assert _refusal(lambda: check_definition("relay", connector_type, {"a": other})).startswith("a must be ")


@pytest.mark.parametrize("empty", [None, "", [], {}])
def test_a_required_field_left_empty_is_missing(empty: object):
    refusal = _refusal(lambda: check_definition("relay", _type("lines", required=True), {"a": empty}))
    assert refusal == "a is required"


def test_a_credential_kind_the_type_does_not_take_is_refused():
    refusal = "credential kind oauth is not one of mcp-command's kinds: none, form"
    assert _refusal(lambda: check_credential_kind("relay", MCP_COMMAND, "oauth")) == refusal
    signed_in = {
        "kind": "oauth",
        "issuer": "https://login.example",
        "resource": _URL,
        "scopes": [],
        "registration_published": True,
        "client_document_accepted": True,
    }
    assert _refusal(lambda: validated_declaration(_record(**_BY_COMMAND, credential=signed_in))) == refusal
    check_credential_kind("relay", MCP_URL, "oauth")


@pytest.mark.parametrize(
    ("by", "fields", "refusal"),
    [
        (_BY_URL, [{"name": "X_Key"}], "field name X_Key must match ^[A-Za-z][A-Za-z0-9-]*$"),
        (_BY_URL, [{"name": "X-Key\n"}], "field name X-Key\n must match ^[A-Za-z][A-Za-z0-9-]*$"),
        (_BY_COMMAND, [{"name": "relay_key"}], "field name relay_key must match ^[A-Z][A-Z0-9_]*$"),
        (_BY_COMMAND, [{"name": "KEY", "prefix": "Bearer "}], "prefix is not a field option of mcp-command"),
        (_BY_URL, [{"name": "X-Key"}, {"name": "x-key"}], "a way's field keys must be unique"),
    ],
)
def test_a_form_is_refused_by_the_type_s_rule_of_its_fields(
    by: dict[str, Any], fields: list[dict[str, Any]], refusal: str
):
    assert _refusal(lambda: validated_declaration(_record(**by, credential=_form(*fields)))) == refusal


def test_a_type_that_compiles_to_no_way_is_refused(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(contract_types, "_CONNECTOR_TYPES", {})
    register_connector_type(_type())
    refusal = _refusal(lambda: validated_declaration(_record(type="sample", definition={})))
    assert refusal == "connector relay_0a1b2c3d declares no way"
