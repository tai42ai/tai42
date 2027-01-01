"""Validator tests for ``connectors/providers.py`` — the MCP server descriptor, the field spec,
the sub-service descriptor, and the connector block with its ways."""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import pytest
from pydantic import BaseModel, ValidationError

from tai42_contract.connectors.installed import InstalledConnector
from tai42_contract.connectors.models import PatchSubServicesRequest
from tai42_contract.connectors.providers import (
    MAX_SUB_SERVICES,
    ConfigFieldSpec,
    ConnectorDescriptor,
    ConnectorLines,
    ConnectorNoun,
    ConnectorWay,
    DetailsLabel,
    LaunchPrepare,
    McpServerDescriptor,
    OAuthEndpoints,
    OAuthSignIn,
    SubServiceDescriptor,
    WayCredential,
    connector_ways_refusal,
)
from tai42_contract.plugins import PluginItem

# === connectors/providers.py ================================================


# -- McpServerDescriptor._check_url ------------------------------------------


def test_mcp_url_valid_schemes_pass():
    for url in ("http://x", "https://x"):
        d = McpServerDescriptor(type="http", url=url)
        assert d.url == url


def test_mcp_url_empty_normalizes_to_none():
    # _check_url returns None for falsy input; type stays the http default which
    # then requires a url -> post_init raises. So drive the empty branch via a
    # stdio descriptor where url is legitimately unset.
    d = McpServerDescriptor(type="stdio", command="run", url="")
    assert d.url is None


@pytest.mark.parametrize("url", ["ftp://x", "ws://x", "wss://x"])
def test_mcp_url_non_http_scheme_raises(url: str) -> None:
    with pytest.raises(ValueError, match=r"MCP server url must use http\(s\):// scheme"):
        McpServerDescriptor(type="http", url=url)


# -- McpServerDescriptor.model_post_init -------------------------------------


def test_mcp_stdio_valid():
    d = McpServerDescriptor(type="stdio", command="run", args=["--x"], env={"A": "1"})
    assert d.command == "run"


def test_mcp_stdio_requires_command():
    with pytest.raises(ValueError, match="stdio MCP server requires command"):
        McpServerDescriptor(type="stdio")


def test_mcp_stdio_forbids_url():
    with pytest.raises(ValueError, match="must not set url/extra_headers"):
        McpServerDescriptor(type="stdio", command="run", url="http://x")


def test_mcp_stdio_forbids_extra_headers():
    with pytest.raises(ValueError, match="must not set url/extra_headers"):
        McpServerDescriptor(type="stdio", command="run", extra_headers={"H": "v"})


def test_mcp_http_valid():
    d = McpServerDescriptor(type="http", url="https://x", extra_headers={"H": "v"})
    assert d.url == "https://x"


def test_mcp_http_requires_url():
    with pytest.raises(ValueError, match="http MCP server requires url"):
        McpServerDescriptor(type="http")


def test_mcp_http_forbids_command_args_env():
    with pytest.raises(ValueError, match="must not set command/args/env"):
        McpServerDescriptor(type="http", url="https://x", command="run")


def test_mcp_transport_type_outside_the_three_launches_raises():
    with pytest.raises(ValidationError, match="Input should be 'http', 'stdio' or 'sandbox'"):
        McpServerDescriptor.model_validate({"type": "websocket", "url": "https://x"})


def test_mcp_sandbox_holds_its_files_and_its_prepare():
    server = McpServerDescriptor.model_validate(
        {
            "type": "sandbox",
            "command": "uvx",
            "args": ["acme-mcp"],
            "env": {"MODE": "plain"},
            "files": {"server.py": "print()"},
            "prepare": {"command": ["uv", "lock"], "keeps": ["uv.lock"]},
        }
    )
    assert server.files == {"server.py": "print()"}
    assert server.prepare == LaunchPrepare(command=["uv", "lock"], keeps=["uv.lock"])


def test_mcp_sandbox_requires_command_and_forbids_url_and_headers():
    with pytest.raises(ValidationError, match="sandbox MCP server requires command"):
        McpServerDescriptor(type="sandbox")
    for reached in ({"url": "https://x"}, {"extra_headers": {"H": "v"}}):
        with pytest.raises(ValidationError, match="sandbox MCP server must not set url/extra_headers"):
            McpServerDescriptor.model_validate({"type": "sandbox", "command": "uvx", **reached})


@pytest.mark.parametrize("launch", [{"type": "http", "url": "https://x"}, {"type": "stdio", "command": "run"}])
@pytest.mark.parametrize("of_a_sandbox", [{"files": {"a.txt": "a"}}, {"prepare": {"command": ["run"]}}])
def test_mcp_files_and_prepare_are_a_sandbox_launch_s_alone(launch: dict[str, Any], of_a_sandbox: dict[str, Any]):
    with pytest.raises(ValidationError, match=f"{launch['type']} MCP server must not set files/prepare"):
        McpServerDescriptor.model_validate({**launch, **of_a_sandbox})


def test_a_sub_service_transport_error_names_its_field_path():
    raw = {
        "id": "acme",
        "ways": [{"id": "token", "label": "Token", "credential": {"kind": "form"}}],
        "sub_services": {
            "files": {"id": "files", "display_name": "Files", "mcp_server": {"type": "sse", "url": "https://x"}}
        },
    }
    with pytest.raises(ValidationError, match=r"sub_services\.files\.mcp_server\.type"):
        ConnectorDescriptor.model_validate(raw)


# -- ConfigFieldSpec._check_key ----------------------------------------------


def test_config_field_key_valid():
    f = ConfigFieldSpec(key="api_key", label="API Key", target="env")
    assert f.key == "api_key"


@pytest.mark.parametrize("key", ["API_KEY", "api_key\n"])
def test_config_field_key_invalid_raises(key: str):
    with pytest.raises(ValueError, match="config field key"):
        ConfigFieldSpec(key=key, label="x", target="env")


def test_config_field_names_what_it_is_sent_as_and_the_text_before_its_value():
    field = ConfigFieldSpec(key="token", label="Token", target="header", name="Authorization", prefix="Bearer ")
    assert (field.name, field.prefix) == ("Authorization", "Bearer ")
    bare = ConfigFieldSpec(key="token", label="Token", target="header")
    assert (bare.name, bare.prefix) == (None, "")


# -- SubServiceDescriptor._check_slug + _check_launch_spec -------------------


def _stdio_sub(sub_id: str = "files") -> SubServiceDescriptor:
    return SubServiceDescriptor(
        id=sub_id,
        display_name="Files",
        mcp_server=McpServerDescriptor(type="stdio", command="run"),
    )


def test_sub_service_slug_valid():
    assert _stdio_sub().id == "files"


def test_sub_service_slug_invalid_raises():
    with pytest.raises(ValueError, match="sub-service id"):
        SubServiceDescriptor(
            id="Bad-Id",
            display_name="x",
            mcp_server=McpServerDescriptor(type="stdio", command="run"),
        )


def test_sub_service_launch_mcp_server_only_valid():
    assert _stdio_sub().mcp_server is not None


def test_sub_service_launch_entry_point_only_valid():
    s = SubServiceDescriptor(id="gmail", display_name="Gmail", entry_point="tai-mcp-x")
    assert s.entry_point == "tai-mcp-x"


def test_sub_service_launch_neither_raises():
    with pytest.raises(ValueError, match="exactly one of mcp_server / entry_point"):
        SubServiceDescriptor(id="files", display_name="x")


def test_sub_service_launch_both_raises():
    with pytest.raises(ValueError, match="exactly one of mcp_server / entry_point"):
        SubServiceDescriptor(
            id="files",
            display_name="x",
            entry_point="tai-mcp-x",
            mcp_server=McpServerDescriptor(type="stdio", command="run"),
        )


# -- ConnectorDescriptor -----------------------------------------------------


def _oauth_sub(sub_id: str = "mail") -> SubServiceDescriptor:
    return SubServiceDescriptor(
        id=sub_id,
        display_name="Mail",
        scopes=["scope.read"],
        mcp_server=McpServerDescriptor(type="http", url="https://m"),
    )


def _declared_way(way_id: str = "signin") -> ConnectorWay:
    return ConnectorWay(
        id=way_id,
        label="Sign in",
        credential=WayCredential(
            kind="oauth",
            oauth=OAuthSignIn(
                endpoints=OAuthEndpoints(authorize="https://a.example.invalid", token="https://t.example.invalid"),
                issuer="https://a.example.invalid",
            ),
        ),
    )


def _discovered_way(way_id: str = "signin") -> ConnectorWay:
    return ConnectorWay(id=way_id, label="Sign in", credential=WayCredential(kind="oauth", oauth=OAuthSignIn()))


def _form_way(way_id: str = "token", target: str = "env", *, keys: tuple[str, ...] = ("api_key",)) -> ConnectorWay:
    return ConnectorWay(
        id=way_id,
        label="Paste a token",
        credential=WayCredential(
            kind="form",
            fields=[
                ConfigFieldSpec.model_validate({"key": key, "label": key, "target": target, "secret": True})
                for key in keys
            ],
        ),
    )


def _connector(**overrides: Any) -> ConnectorDescriptor:
    base: dict[str, Any] = {
        "id": "acme",
        "category": "productivity",
        "ways": [_declared_way()],
        "sub_services": {"mail": _oauth_sub()},
    }
    base.update(overrides)
    return ConnectorDescriptor(**base)


def test_a_connector_id_is_a_slug():
    assert _connector(id="acme_mail").id == "acme_mail"
    for refused in ("Acme", "acme\n"):
        with pytest.raises(ValidationError, match="connector id must match"):
            _connector(id=refused)


def test_a_connector_s_words_and_its_cardinality_have_defaults():
    connector = ConnectorDescriptor(id="acme", ways=[_form_way()])
    assert connector.category == "other"
    assert connector.cardinality == "one"
    assert connector.noun == ConnectorNoun(one="connection", many="connections")
    assert connector.details_labels == []
    assert connector.lines == ConnectorLines(about=None, connect=None)


def test_a_connector_declares_its_words_and_its_cardinality():
    connector = _connector(
        noun={"one": "number", "many": "numbers"},
        cardinality="many",
        details_labels=[{"key": "region", "label": "Region"}],
        lines={"about": "Runs in a sandbox.", "connect": "It receives what you enter."},
    )
    assert (connector.noun.one, connector.noun.many) == ("number", "numbers")
    assert connector.cardinality == "many"
    assert connector.details_labels == [DetailsLabel(key="region", label="Region")]
    assert connector.lines.connect == "It receives what you enter."
    with pytest.raises(ValidationError, match=r"noun\.few"):
        _connector(noun={"one": "number", "many": "numbers", "few": "numbers"})


@pytest.mark.parametrize("written", [3600, "PT1H", timedelta(hours=1)])
def test_a_connector_declares_its_session_life_and_its_written_form_reads_back(written: object):
    connector = _connector(session_ttl=written)
    assert connector.session_ttl == timedelta(hours=1)
    assert ConnectorDescriptor.model_validate(connector.model_dump(mode="json")) == connector
    assert _connector().session_ttl is None


@pytest.mark.parametrize("refused", [0, -1, "-PT1H"])
def test_a_connector_s_session_life_is_above_zero(refused: object):
    with pytest.raises(ValidationError, match="Input should be greater than 0 seconds"):
        _connector(session_ttl=refused)


def test_sub_service_keys_match_their_ids():
    with pytest.raises(ValidationError, match=r"must match sub\.id"):
        _connector(sub_services={"other": _oauth_sub()})


def test_a_connector_may_reach_no_sub_service():
    connector = _connector(ways=[_form_way(target="env")], sub_services={})
    assert connector.sub_services == {}


def test_an_entry_point_sub_service_requires_the_launcher():
    sub = SubServiceDescriptor(id="files", display_name="Files", entry_point="tai-mcp-files")
    with pytest.raises(ValidationError, match="requires pkg_manager"):
        _connector(ways=[_form_way()], sub_services={"files": sub})
    assert _connector(ways=[_form_way()], sub_services={"files": sub}, pkg_manager="uvx").pkg_manager == "uvx"


def test_a_way_id_is_a_slug_and_its_label_is_not_empty():
    with pytest.raises(ValidationError, match="way id must match"):
        _form_way("Token")
    with pytest.raises(ValidationError):
        ConnectorWay(id="token", label="", credential=WayCredential(kind="form"))


def test_an_oauth_credential_has_its_sign_in_and_no_fields():
    with pytest.raises(ValidationError, match="requires its oauth sign-in"):
        WayCredential(kind="oauth")
    with pytest.raises(ValidationError, match="takes no fields"):
        WayCredential(kind="oauth", oauth=OAuthSignIn(), fields=[ConfigFieldSpec(key="k", label="k", target="env")])


def test_a_form_credential_has_no_sign_in_and_unique_field_keys():
    with pytest.raises(ValidationError, match="takes no oauth sign-in"):
        WayCredential(kind="form", oauth=OAuthSignIn())
    with pytest.raises(ValidationError, match="field keys must be unique"):
        _form_way(keys=("api_key", "api_key"))


def test_a_none_credential_holds_nothing():
    assert WayCredential(kind="none").fields == []
    with pytest.raises(ValidationError, match="takes no fields"):
        WayCredential(kind="none", fields=[ConfigFieldSpec(key="k", label="k", target="env")])
    with pytest.raises(ValidationError, match="takes no oauth sign-in"):
        WayCredential(kind="none", oauth=OAuthSignIn())


def test_an_external_credential_may_hold_fields_and_has_no_sign_in():
    fields = [ConfigFieldSpec(key="k", label="k", target="env")]
    assert WayCredential(kind="external", fields=fields).fields == fields
    with pytest.raises(ValidationError, match="takes no oauth sign-in"):
        WayCredential(kind="external", oauth=OAuthSignIn())


def test_an_external_way_names_its_page_and_no_other_way_does():
    way = ConnectorWay(id="hosted", label="Hosted", credential=WayCredential(kind="external"), page="connect")
    assert way.page == "connect"
    with pytest.raises(ValidationError, match="an external way names its page, and no other way does"):
        ConnectorWay(id="hosted", label="Hosted", credential=WayCredential(kind="external"))
    with pytest.raises(ValidationError, match="an external way names its page, and no other way does"):
        ConnectorWay(id="open", label="Open", credential=WayCredential(kind="none"), page="connect")


def test_a_sign_in_names_the_errors_its_service_answers_for_a_dead_grant():
    assert OAuthSignIn().dead_grant_errors == []
    assert OAuthSignIn(dead_grant_errors=["grant_gone"]).dead_grant_errors == ["grant_gone"]


def test_a_sign_in_declares_its_endpoints_and_issuer_together():
    with pytest.raises(ValidationError, match="together, or neither"):
        OAuthSignIn(endpoints=OAuthEndpoints(authorize="https://a", token="https://t"))
    with pytest.raises(ValidationError, match="together, or neither"):
        OAuthSignIn(issuer="https://a.example.invalid")
    assert OAuthSignIn().is_discovered


def test_a_sign_in_issuer_is_https_or_loopback_http():
    assert (
        OAuthSignIn(
            endpoints=OAuthEndpoints(authorize="http://127.0.0.1/a", token="http://127.0.0.1/t"),
            issuer="http://127.0.0.1:9000",
        ).issuer
        == "http://127.0.0.1:9000"
    )
    with pytest.raises(ValidationError, match="loopback"):
        OAuthSignIn(
            endpoints=OAuthEndpoints(authorize="https://a", token="https://t"), issuer="http://a.example.invalid"
        )


@pytest.mark.parametrize("address", ["ftp//x", "x.example.invalid/token", "http://x.example.invalid/token", "ftp://x"])
@pytest.mark.parametrize("endpoint", ["authorize", "token", "revoke"])
def test_a_sign_in_address_is_https_or_loopback_http(endpoint: str, address: str):
    addresses = {"authorize": "https://a.example.invalid", "token": "https://t.example.invalid", endpoint: address}
    with pytest.raises(ValidationError, match=re.escape(f"{endpoint} {address!r} must be a")):
        OAuthEndpoints.model_validate(addresses)
    assert OAuthEndpoints.model_validate({**addresses, endpoint: "http://localhost:9000/x"})


def test_a_connector_declares_one_oauth_way_at_most():
    with pytest.raises(ValidationError, match="more than one oauth way"):
        _connector(ways=[_declared_way("one"), _declared_way("two")])


def test_a_declared_sign_in_needs_scopes_on_every_sub_service():
    sub = SubServiceDescriptor(
        id="mail", display_name="Mail", mcp_server=McpServerDescriptor(type="http", url="https://m")
    )
    with pytest.raises(ValidationError, match="scopes must be non-empty"):
        _connector(sub_services={"mail": sub})


def test_a_discovered_sign_in_reads_one_http_server():
    connector = _connector(ways=[_discovered_way()], sub_services={"a": _oauth_sub("a"), "b": _oauth_sub("b")})
    assert connector.is_discovered
    assert connector.discovery_url == "https://m"
    stdio = SubServiceDescriptor(
        id="files", display_name="Files", mcp_server=McpServerDescriptor(type="stdio", command="run")
    )
    with pytest.raises(ValidationError, match="must declare an http mcp_server"):
        _connector(ways=[_discovered_way()], sub_services={"files": stdio})
    other = SubServiceDescriptor(
        id="b", display_name="B", mcp_server=McpServerDescriptor(type="http", url="https://other")
    )
    with pytest.raises(ValidationError, match="share one mcp_server url"):
        _connector(ways=[_discovered_way()], sub_services={"a": _oauth_sub("a"), "b": other})


def test_a_declared_connector_has_no_discovery_url():
    connector = _connector()
    assert not connector.is_discovered
    with pytest.raises(RuntimeError, match="no discovered sign-in"):
        _ = connector.discovery_url


def test_a_form_field_target_matches_the_sub_services_channel():
    stdio = SubServiceDescriptor(
        id="files", display_name="Files", mcp_server=McpServerDescriptor(type="stdio", command="run")
    )
    assert _connector(ways=[_form_way(target="env")], sub_services={"files": stdio})
    with pytest.raises(ValidationError, match="must match the transport channel"):
        _connector(ways=[_form_way(target="header")], sub_services={"files": stdio})
    http = SubServiceDescriptor(
        id="web", display_name="Web", mcp_server=McpServerDescriptor(type="http", url="https://m")
    )
    with pytest.raises(ValidationError, match="one transport channel"):
        _connector(ways=[_form_way(target="env")], sub_services={"files": stdio, "web": http})


def test_a_sandbox_launch_takes_its_fields_in_its_environment():
    sandbox = SubServiceDescriptor(
        id="default", display_name="Own", mcp_server=McpServerDescriptor(type="sandbox", command="uvx")
    )
    assert _connector(ways=[_form_way(target="env")], sub_services={"default": sandbox})
    with pytest.raises(ValidationError, match="must match the transport channel 'env'"):
        _connector(ways=[_form_way(target="header")], sub_services={"default": sandbox})


def test_a_header_field_of_a_connector_with_no_sub_service_is_refused():
    with pytest.raises(ValidationError, match="a field's target names no server"):
        _connector(ways=[_form_way(target="header")], sub_services={})


def test_the_way_lookups():
    connector = _connector(ways=[_form_way(target="header"), _declared_way()])
    assert connector.way("token") is not None
    assert connector.way("nope") is None
    assert connector.oauth_way is not None
    assert connector.oauth_way.id == "signin"
    assert connector.sign_in is not None
    form_only = _connector(ways=[_form_way(target="header")])
    assert form_only.oauth_way is None
    assert form_only.sign_in is None


def test_the_ways_refusal_names_the_declaration_s_source_and_the_connector():
    assert connector_ways_refusal("plugin item acme-tools", _connector(ways=[])) == (
        "plugin item acme-tools: connector acme declares no way"
    )
    twice = _connector(ways=[_form_way("token", target="header"), _form_way("token", target="header")])
    assert connector_ways_refusal("connector mine", twice) == "connector mine: connector acme declares way token twice"
    assert connector_ways_refusal("plugin item acme-tools", _connector()) is None


# -- the plugin item's connector ---------------------------------------------


def _item(block: dict[str, Any]) -> dict[str, Any]:
    return {"kind": "tool", "name": "acme-tools", "module": "acme.tools", "description": "d", "connector": block}


def _installed(block: dict[str, Any]) -> dict[str, Any]:
    return {"item": "acme-tools", "plugin": "acme", "display_name": "Acme", "connector": block}


def _refused_at_each_read(block: dict[str, Any], refusal: str) -> None:
    with pytest.raises(ValidationError, match=re.escape(refusal)):
        PluginItem.model_validate(_item(block))
    with pytest.raises(ValidationError, match=re.escape(refusal)):
        InstalledConnector.model_validate(_installed(block))


def _block(connector_id: str = "acme", sub_ids: tuple[str, ...] = ("mail",)) -> dict[str, Any]:
    return _connector(id=connector_id, sub_services={sub_id: _oauth_sub(sub_id) for sub_id in sub_ids}).model_dump()


@pytest.mark.parametrize(
    ("refused_id", "rule"),
    [
        ("a" * 33, "is longer than 32 characters"),
        ("acme__mail", "must not hold __ or end in _"),
        ("acme_", "must not hold __ or end in _"),
    ],
)
def test_a_plugin_item_s_connector_and_sub_service_ids_keep_the_ids_rule(refused_id: str, rule: str):
    _refused_at_each_read(_block(refused_id), f"plugin item acme-tools: connector name {refused_id} {rule}")
    _refused_at_each_read(
        _block(sub_ids=("mail", refused_id)), f"plugin item acme-tools: sub-service name {refused_id} {rule}"
    )


def test_a_plugin_item_s_ids_hold_32_characters():
    longest = "a" * 32
    assert PluginItem.model_validate(_item(_block(longest, (longest,)))).connector is not None
    assert InstalledConnector.model_validate(_installed(_block(longest, (longest,)))).connector.id == longest


def test_a_descriptor_alone_keeps_an_id_past_a_plugin_item_s_length():
    assert _connector(id=f"{'a' * 32}_0a1b2c3d").id.endswith("_0a1b2c3d")


def test_a_connector_declares_no_more_sub_services_than_a_connection_holds():
    most = tuple(f"s{index}" for index in range(MAX_SUB_SERVICES))
    assert PatchSubServicesRequest(enabled_sub_services=list(most))
    block = _block(sub_ids=most)
    assert PluginItem.model_validate(_item(block)).connector is not None
    block["sub_services"]["more"] = _oauth_sub("more").model_dump()
    _refused_at_each_read(block, f"at most {MAX_SUB_SERVICES} items")
    with pytest.raises(ValidationError, match=f"at most {MAX_SUB_SERVICES} items"):
        PatchSubServicesRequest(enabled_sub_services=[*most, "more"])


def test_a_declaration_s_refusal_names_the_item_and_keeps_its_place():
    block = _block()
    block["ways"][0]["credential"]["oauth"]["endpoints"]["token"] = "ftp//x"
    _refused_at_each_read(block, "plugin item acme-tools: token 'ftp//x' must be a https or http URL")
    with pytest.raises(ValidationError) as refused:
        PluginItem.model_validate(_item(block))
    (error,) = refused.value.errors()
    assert error["loc"] == ("connector", "ways", 0, "credential", "oauth", "endpoints", "token")
    assert error["input"] == "ftp//x"


def _with_too_many_sub_services(block: dict[str, Any]) -> None:
    names = [f"s{index}" for index in range(MAX_SUB_SERVICES + 1)]
    block["sub_services"] = {name: _oauth_sub(name).model_dump() for name in names}


def _with_no_label(block: dict[str, Any]) -> None:
    del block["ways"][0]["label"]


def _with_an_unknown_key(block: dict[str, Any]) -> None:
    block["client_id_env"] = "X"


def _with_a_bad_credential_kind(block: dict[str, Any]) -> None:
    block["ways"][0]["credential"]["kind"] = "zz"


@pytest.mark.parametrize(
    "spoil", [_with_too_many_sub_services, _with_no_label, _with_an_unknown_key, _with_a_bad_credential_kind]
)
@pytest.mark.parametrize(("model", "entry"), [(PluginItem, _item), (InstalledConnector, _installed)])
def test_a_refusal_of_pydantic_s_own_names_the_item_once_and_changes_nothing_else(
    model: type[BaseModel], entry: Callable[[dict[str, Any]], dict[str, Any]], spoil: Callable[[dict[str, Any]], None]
):
    block = _block()
    spoil(block)
    with pytest.raises(ValidationError) as unsourced:
        ConnectorDescriptor.model_validate(block)
    with pytest.raises(ValidationError) as refused:
        model.model_validate(entry(block))
    assert refused.value.errors(include_url=False) == [
        {**error, "loc": ("connector", *error["loc"]), "msg": f"plugin item acme-tools: {error['msg']}"}
        for error in unsourced.value.errors(include_url=False)
    ]


def test_an_installed_connector_reads_its_cardinality_off_its_declaration():
    entry = InstalledConnector.model_validate(_installed({**_block(), "cardinality": "many"}))
    assert entry.cardinality == "many"
    assert "cardinality" not in entry.model_dump()
    with pytest.raises(ValidationError, match="cardinality"):
        InstalledConnector.model_validate({**_installed(_block()), "cardinality": "many"})


def test_an_unknown_key_is_refused():
    with pytest.raises(ValidationError, match="extra"):
        ConnectorDescriptor.model_validate({"id": "acme", "ways": [], "client_id_env": "X"})
