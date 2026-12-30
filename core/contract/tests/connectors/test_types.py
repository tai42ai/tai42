"""The custom connector's record and credentials, and the registry its type is read from."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import ValidationError

from tai42_contract.connectors import types
from tai42_contract.connectors.providers import (
    ConnectorDescriptor,
    ConnectorLines,
    ConnectorWay,
    McpServerDescriptor,
    SubServiceDescriptor,
    WayCredential,
)
from tai42_contract.connectors.types import (
    ConnectorType,
    ConnectorTypeFacts,
    CredentialRule,
    CustomConnectorRecord,
    DefinitionField,
    FormCredential,
    NoCredential,
    OAuthCredential,
    connector_types,
    get_connector_type,
    lines_for_owner,
    register_connector_type,
)

_AT = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _own_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(types, "_CONNECTOR_TYPES", {})


def _record(**fields: Any) -> CustomConnectorRecord:
    return CustomConnectorRecord.model_validate(
        {
            "owner": "alice",
            "connector_id": "relay_0a1b2c3d",
            "name": "relay",
            "display_name": "Relay",
            "type": "by-address",
            "definition": {"address": "https://relay.example/mcp"},
            "credential": {"kind": "none"},
            "created_at": _AT,
            "updated_at": _AT,
            **fields,
        }
    )


def _compile(record: CustomConnectorRecord) -> ConnectorDescriptor:
    server = McpServerDescriptor(type="http", url=record.definition["address"])
    return ConnectorDescriptor(
        id=record.connector_id,
        category=record.category,
        ways=[ConnectorWay(id="connect", label="Connect", credential=WayCredential(kind="none"))],
        sub_services={
            "default": SubServiceDescriptor(id="default", display_name=record.display_name, mcp_server=server)
        },
    )


def _type(type_id: str = "by-address", **fields: Any) -> ConnectorType:
    return ConnectorType.model_validate(
        {
            "id": type_id,
            "label": "By address",
            "description": "A server at an address.",
            "launch": "http",
            "definition": [{"field": "address", "label": "Address", "kind": "url", "required": True}],
            "credential": {"kinds": ["none"]},
            "compile": _compile,
            **fields,
        }
    )


def test_a_record_is_read_as_a_connector_through_its_registered_type():
    register_connector_type(_type())
    record = _record()

    connector_type = get_connector_type(record.type)
    assert connector_type is not None
    descriptor = connector_type.compile(record)

    assert descriptor.id == "relay_0a1b2c3d"
    server = descriptor.sub_services["default"].mcp_server
    assert server is not None
    assert server.url == "https://relay.example/mcp"


def test_the_types_are_listed_in_the_order_they_were_registered():
    for type_id in ("second", "first"):
        register_connector_type(_type(type_id))
    assert [connector_type.id for connector_type in connector_types()] == ["second", "first"]
    assert get_connector_type("third") is None


def test_one_id_names_one_type():
    register_connector_type(_type())
    with pytest.raises(ValueError, match="'by-address' already registered"):
        register_connector_type(_type(label="Another"))
    assert [connector_type.label for connector_type in connector_types()] == ["By address"]


def test_a_type_declares_the_common_case_by_default():
    connector_type = _type()
    assert (connector_type.session, connector_type.runs_as, connector_type.listing) == ("connection", "none", "connect")
    assert connector_type.lines == ConnectorLines()
    (field,) = connector_type.definition
    assert (field.help, field.example, field.ends_connections, field.starts) == ("", None, False, False)
    assert connector_type.credential == CredentialRule(kinds=("none",), field_name=None, prefix=False)


def test_a_type_s_facts_are_a_document_without_its_compile():
    facts = ConnectorTypeFacts.model_validate(_type().model_dump(exclude={"compile"}))
    assert ConnectorTypeFacts.model_validate_json(facts.model_dump_json()) == facts
    assert "compile" not in ConnectorTypeFacts.model_json_schema()["properties"]


@pytest.mark.parametrize(
    "fields",
    [
        {"launch": "stdio"},
        {"session": "caller"},
        {"listing": "never"},
        {"credential": {"kinds": ["external"]}},
        {"credential": {"kinds": []}},
        {"definition": [{"field": "a", "label": "A", "kind": "number", "required": True}]},
        {"transport": "http"},
    ],
)
def test_a_type_outside_the_declared_shape_is_refused(fields: dict[str, Any]):
    with pytest.raises(ValidationError):
        _type(**fields)


def test_a_field_s_example_is_a_value_of_its_kind():
    examples = [("text", "uvx"), ("lines", ["--quiet"]), ("pairs", {"MODE": "fast"})]
    for kind, example in examples:
        field = DefinitionField.model_validate(
            {"field": "a", "label": "A", "kind": kind, "required": False, "example": example}
        )
        assert field.example == example


def test_a_type_s_lines_name_the_record_s_owner():
    lines = ConnectorLines(about="Runs for you.", connect="This is <owner display name>'s server.")
    assert lines_for_owner(lines, "Alice") == ConnectorLines(about="Runs for you.", connect="This is Alice's server.")
    assert lines_for_owner(ConnectorLines(), "Alice") == ConnectorLines()


def test_a_record_is_a_private_team_thing_until_shared():
    record = _record()
    assert record.visibility == "private"
    assert (record.description, record.category, record.prepared, record.sandbox_profile) == ("", "other", {}, None)
    assert record.reshared(["bob"]).is_shared_with("bob")
    assert CustomConnectorRecord.model_validate_json(record.model_dump_json()) == record


def test_a_record_s_session_life_is_whole_seconds_above_zero():
    assert _record().session_ttl_seconds is None
    record = _record(session_ttl_seconds=3600)
    assert record.model_dump(mode="json")["session_ttl_seconds"] == 3600
    assert CustomConnectorRecord.model_validate_json(record.model_dump_json()) == record
    for refused in (0, -1, 1.5):
        with pytest.raises(ValidationError, match="session_ttl_seconds"):
            _record(session_ttl_seconds=refused)


@pytest.mark.parametrize(
    ("fields", "refusal"),
    [
        ({"display_name": ""}, "display_name must be non-empty"),
        ({"display_name": "Relay\nTwo"}, "display_name must be a single line"),
        ({"description": "one\ntwo"}, "description must be a single line"),
        ({"address": "https://relay.example"}, "Extra inputs"),
        ({"owner": ""}, "connector"),
    ],
)
def test_a_record_s_words_are_one_line_and_its_fields_known(fields: dict[str, Any], refusal: str):
    with pytest.raises(ValidationError, match=refusal):
        _record(**fields)


def test_a_credential_is_read_by_its_kind():
    signed_in = {
        "kind": "oauth",
        "issuer": "https://login.example",
        "resource": "https://relay.example/mcp",
        "scopes": ["read"],
        "registration_published": True,
        "client_document_accepted": False,
    }
    assert isinstance(_record().credential, NoCredential)
    assert _record(credential=signed_in).credential == OAuthCredential.model_validate(signed_in)
    with pytest.raises(ValidationError, match="client"):
        _record(credential={**signed_in, "client": {"client_id": "abc"}})
    with pytest.raises(ValidationError, match="external"):
        _record(credential={"kind": "external"})


def test_a_form_field_is_a_required_secret_unless_said_otherwise():
    credential = FormCredential.model_validate({"kind": "form", "fields": [{"name": "X-Api-Key", "label": "Key"}]})
    (field,) = credential.fields
    assert (field.secret, field.required, field.prefix) == (True, True, "")


@pytest.mark.parametrize(
    ("fields", "refusal"),
    [
        ([], "a form credential declares at least one field"),
        ([{"name": "TOKEN", "label": "Token"}, {"name": "TOKEN", "label": "Again"}], "field TOKEN is declared twice"),
    ],
)
def test_a_form_declares_its_fields_each_once(fields: list[dict[str, str]], refusal: str):
    with pytest.raises(ValidationError, match=refusal):
        _record(credential={"kind": "form", "fields": fields})
