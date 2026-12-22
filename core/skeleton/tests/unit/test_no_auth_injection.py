"""No-auth token-injection paths in prepare_managed_request.

OAuth: token injected as http Bearer / stdio _meta. No-auth with client config:
headers merged (http) or env merged (stdio), NO token, NO _meta. No credential:
inject nothing.
"""

from __future__ import annotations

from tai42_contract.connectors.models import ConnectorRef
from tai42_contract.manifest import MCPConfig, TaiMCPConfig

# Bind app before importing the adapter seam.
import tai42_skeleton.app.instance  # noqa: F401
from tai42_skeleton.connectors.token_injection import (
    CONNECTOR_META_TOKEN_KEY,
    ManagedAuth,
    prepare_managed_request,
)

CONN_ID = "11111111-1111-1111-1111-111111111111"


def _config(*, transport: str = "http") -> TaiMCPConfig:
    if transport == "http":
        inner = MCPConfig(type="http", url="https://acme.test/mcp", headers={})
    else:
        inner = MCPConfig(type="stdio", command="uvx", args=["x"])
    return TaiMCPConfig(
        title="acme_api_prod",
        config=inner,
        managed=ConnectorRef(
            connector_id="acme",
            sub_service="api",
        ),
    )


def test_prepare_request_none_injects_nothing():
    cfg = _config()
    out_cfg, meta = prepare_managed_request(cfg, None, "http")
    assert out_cfg is cfg
    assert meta is None


def test_prepare_request_oauth_http_bearer():
    cfg = _config(transport="http")
    out_cfg, meta = prepare_managed_request(cfg, ManagedAuth(connection_id=CONN_ID, access_token="tok"), "http")
    assert meta is None
    assert out_cfg.config.headers is not None
    assert out_cfg.config.headers["authorization"] == "Bearer tok"


def test_prepare_request_oauth_stdio_meta():
    cfg = _config(transport="stdio")
    _out_cfg, meta = prepare_managed_request(cfg, ManagedAuth(connection_id=CONN_ID, access_token="tok"), "stdio")
    assert meta == {CONNECTOR_META_TOKEN_KEY: "tok"}


def test_prepare_request_no_auth_http_headers():
    cfg = _config(transport="http")
    auth = ManagedAuth(connection_id=CONN_ID, headers={"x-api-key": "k-123"})
    out_cfg, meta = prepare_managed_request(cfg, auth, "http")
    assert meta is None
    assert out_cfg.config.headers is not None
    assert out_cfg.config.headers["x-api-key"] == "k-123"
    # No bearer token injected.
    assert "authorization" not in out_cfg.config.headers


def test_prepare_request_no_auth_stdio_env():
    cfg = _config(transport="stdio")
    auth = ManagedAuth(connection_id=CONN_ID, env={"API_KEY": "k-123"})
    out_cfg, meta = prepare_managed_request(cfg, auth, "stdio")
    # No _meta token for no-auth stdio.
    assert meta is None
    assert out_cfg.config.env is not None
    assert out_cfg.config.env["API_KEY"] == "k-123"
