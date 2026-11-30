"""Validator tests for ``connectors/providers.py`` — the MCP server descriptor, the field spec,
the sub-service descriptor, and the connector block with its ways."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from tai42_contract.connectors.providers import (
    ConfigFieldSpec,
    ConnectorDescriptor,
    ConnectorWay,
    McpServerDescriptor,
    OAuthEndpoints,
    OAuthSignIn,
    SubServiceDescriptor,
    WayCredential,
    connector_ways_refusal,
)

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


def test_mcp_transport_type_outside_http_and_stdio_raises():
    with pytest.raises(ValidationError, match="Input should be 'http' or 'stdio'"):
        McpServerDescriptor.model_validate({"type": "websocket", "url": "https://x"})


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


def test_config_field_key_invalid_raises():
    with pytest.raises(ValueError, match="config field key"):
        ConfigFieldSpec(key="API_KEY", label="x", target="env")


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
            fields=[ConfigFieldSpec(key=key, label=key, target=target, secret=True) for key in keys],  # type: ignore[arg-type]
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
    with pytest.raises(ValidationError, match="connector id must match"):
        _connector(id="Acme")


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


def test_the_ways_refusal_names_the_item_and_the_connector():
    assert connector_ways_refusal("acme-tools", _connector(ways=[])) == (
        "plugin item acme-tools: connector acme declares no way"
    )
    twice = _connector(ways=[_form_way("token", target="header"), _form_way("token", target="header")])
    assert connector_ways_refusal("acme-tools", twice) == (
        "plugin item acme-tools: connector acme declares way token twice"
    )
    assert connector_ways_refusal("acme-tools", _connector()) is None


def test_an_unknown_key_is_refused():
    with pytest.raises(ValidationError, match="extra"):
        ConnectorDescriptor.model_validate({"id": "acme", "ways": [], "client_id_env": "X"})
