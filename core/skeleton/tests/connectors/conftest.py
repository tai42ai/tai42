"""Shared offline fixtures + descriptor/record builders for the connectors suite.

Every backend (Redis / Postgres / HTTP / MCP) is faked at the kit ``client_ctx``
seam; no real network or process is touched. Crypto/state secrets are injected
via env.
"""

from __future__ import annotations

import base64
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Literal

import pytest
from pydantic import SecretStr
from tai42_contract.connectors.installed import InstalledConnector
from tai42_contract.connectors.models import ConnectionGrant, ConnectionRecord, ConnectionState
from tai42_contract.connectors.providers import (
    ConfigFieldSpec,
    ConnectorCardinality,
    ConnectorDescriptor,
    ConnectorWay,
    McpServerDescriptor,
    OAuthEndpoints,
    OAuthSignIn,
    SubServiceDescriptor,
    WayCredential,
)
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.connectors.oauth import authorization, discovery
from tai42_skeleton.connectors.providers import registry
from tai42_skeleton.connectors.runtime import refresh_owner
from tai42_skeleton.connectors.store import client_store

from .._deployment_settings import turn_default_database_on
from .client_store_fake import FakeClientStore
from .oauth_fakes import FakeOAuthServer, serve

# Deterministic test secrets: a 32-byte KEK and a 32-byte state-HMAC key.
TEST_KEK_B64 = base64.b64encode(bytes(range(32))).decode("ascii")
TEST_HMAC_B64 = base64.b64encode(bytes(range(32, 64))).decode("ascii")

CID = "11111111-1111-4111-8111-111111111111"
CID2 = "22222222-2222-4222-8222-222222222222"
OWNER = "user:alice"
ACME_ISSUER = "https://acme.test"
VENDOR_CLIENT = authorization.ResolvedClient(
    client_id="client-123", client_secret="secret-xyz", auth_method="client_secret_post", source="manual"
)


@pytest.fixture(autouse=True)
def crypto_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Provision the two engine secrets + a permissive redirect allow-list.

    Autouse so any test exercising encrypt/sign/authorize has them; a test that
    wants them absent deletes the var and resets the cache itself.
    """
    monkeypatch.setenv("CONNECTORS_KEK", TEST_KEK_B64)
    monkeypatch.setenv("CONNECTORS_STATE_HMAC_KEY", TEST_HMAC_B64)
    monkeypatch.setenv(
        "CONNECTORS_REDIRECT_URI_ALLOWLIST",
        "https://app.example.com,http://localhost:5173",
    )
    reset_all_settings()


@pytest.fixture(autouse=True)
def _default_database(monkeypatch: pytest.MonkeyPatch) -> None:
    turn_default_database_on(monkeypatch)


@pytest.fixture(autouse=True)
def client_store_fake(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> FakeClientStore:
    """Every offline test reaches an in-memory client store; a real-Postgres test keeps the real one."""
    fake = FakeClientStore()
    if request.node.get_closest_marker("integration") is None:
        monkeypatch.setattr(client_store, "active_client_store", lambda: fake)
    return fake


@pytest.fixture
def allow_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let the URL guard reach a loopback server."""
    monkeypatch.setenv("TAI_URL_GUARD_ALLOW_CIDRS", '["127.0.0.0/8"]')
    reset_all_settings()


@pytest.fixture
def fresh_discovery_cache() -> Iterator[None]:
    """Clear the OAuth discovery cache before and after the test."""
    discovery.reset_discovery_cache()
    yield
    discovery.reset_discovery_cache()


@pytest.fixture
def fresh_refresh_owner() -> Iterator[None]:
    """Reset the refresh owner before and after the test."""
    refresh_owner.reset()
    yield
    refresh_owner.reset()


@pytest.fixture
def fake() -> Iterator[FakeOAuthServer]:
    """A loopback OAuth protocol server."""
    yield from serve()


# -- Descriptor / record builders -------------------------------------------


def oauth_way(sign_in: OAuthSignIn, *, way_id: str = "signin") -> ConnectorWay:
    return ConnectorWay(id=way_id, label="Sign in", credential=WayCredential(kind="oauth", oauth=sign_in))


def form_way(fields: list[ConfigFieldSpec], *, way_id: str = "key") -> ConnectorWay:
    return ConnectorWay(id=way_id, label="Key", credential=WayCredential(kind="form", fields=fields))


def form_descriptor(connector_id: str, *sub_services: str) -> ConnectorDescriptor:
    """A connector of one declared ``form`` way and one http sub-service per name of ``sub_services``."""
    server = McpServerDescriptor(type="http", url="https://acme.test/mcp")
    return ConnectorDescriptor(
        id=connector_id,
        ways=[form_way([ConfigFieldSpec(key="token", label="Token", target="header")])],
        sub_services={sub: SubServiceDescriptor(id=sub, display_name=sub, mcp_server=server) for sub in sub_services},
    )


def make_oauth_descriptor(
    *,
    connector_id: str = "acme",
    revoke: str | None = "https://acme.test/revoke",
    extra_authorize_params: dict[str, str] | None = None,
) -> ConnectorDescriptor:
    """A connector with one declared ``oauth`` way and two http sub-services."""
    return ConnectorDescriptor(
        id=connector_id,
        category="productivity",
        ways=[
            oauth_way(
                OAuthSignIn(
                    endpoints=OAuthEndpoints(
                        authorize="https://acme.test/authorize",
                        token="https://acme.test/token",
                        revoke=revoke,
                    ),
                    issuer=ACME_ISSUER,
                    extra_authorize_params=extra_authorize_params or {},
                )
            )
        ],
        sub_services={
            "mail": SubServiceDescriptor(
                id="mail",
                display_name="Mail",
                scopes=["mail.read", "mail.send"],
                mcp_server=McpServerDescriptor(type="http", url="https://acme.test/mcp/mail"),
            ),
            "cal": SubServiceDescriptor(
                id="cal",
                display_name="Calendar",
                scopes=["cal.read"],
                mcp_server=McpServerDescriptor(type="http", url="https://acme.test/mcp/cal"),
            ),
        },
    )


def make_discovered_descriptor(
    *,
    mcp_url: str = "https://mcp.example.com/mcp",
    connector_id: str = "remote",
    scopes: list[str] | None = None,
) -> ConnectorDescriptor:
    """A connector with a discovered ``oauth`` way and two sub-services on one MCP URL."""
    return ConnectorDescriptor(
        id=connector_id,
        category="dev-tools",
        ways=[oauth_way(OAuthSignIn())],
        sub_services={
            "files": SubServiceDescriptor(
                id="files",
                display_name="Files",
                scopes=scopes or [],
                mcp_server=McpServerDescriptor(type="http", url=mcp_url),
            ),
            "notes": SubServiceDescriptor(
                id="notes",
                display_name="Notes",
                mcp_server=McpServerDescriptor(type="http", url=mcp_url, extra_headers={"X-Area": "notes"}),
            ),
        },
    )


def make_form_stdio_descriptor(*, connector_id: str = "widgets") -> ConnectorDescriptor:
    """A connector with one ``form`` way whose single sub-service is pkg-launched (uvx)."""
    return ConnectorDescriptor(
        id=connector_id,
        category="data",
        pkg_manager="uvx",
        pkg_version="1.2.3",
        ways=[form_way([ConfigFieldSpec(key="api_key", label="API Key", target="env", secret=True)])],
        sub_services={
            "search": SubServiceDescriptor(id="search", display_name="Search", entry_point="tai-mcp-widgets"),
        },
    )


def make_form_http_descriptor(*, connector_id: str = "httpsvc") -> ConnectorDescriptor:
    """A connector with one ``form`` way whose sub-service is a fully-declared http server."""
    return ConnectorDescriptor(
        id=connector_id,
        category="data",
        ways=[form_way([ConfigFieldSpec(key="token", label="Token", target="header")])],
        sub_services={
            "main": SubServiceDescriptor(
                id="main",
                display_name="Main",
                mcp_server=McpServerDescriptor(type="http", url="https://httpsvc.test/mcp"),
            ),
        },
    )


def installed(
    descriptor: ConnectorDescriptor, *, item: str | None = None, cardinality: ConnectorCardinality = "one"
) -> InstalledConnector:
    """The installed-connector entry of ``descriptor``, shipped by the item ``item`` (its id by default).

    ``cardinality`` is written into the descriptor whatever it declares, as the install writes it.
    """
    return InstalledConnector(
        item=item or descriptor.id,
        plugin=item or descriptor.id,
        display_name=descriptor.id.capitalize(),
        connector=descriptor.model_copy(update={"cardinality": cardinality}),
    )


@pytest.fixture
def fresh_connectors() -> Iterator[None]:
    """The connectors a test installs, on none, are gone with it."""
    with registry.registrations_fresh():
        yield


def install(*descriptors: ConnectorDescriptor, cardinality: ConnectorCardinality = "one") -> None:
    """Make ``descriptors`` the registry's installed connectors, each of ``cardinality``."""
    registry.reset_registry()
    for descriptor in descriptors:
        registry.register_connector(installed(descriptor, cardinality=cardinality))


def make_oauth_record(
    *,
    connection_id: str = CID,
    connector_id: str = "acme",
    owner: str = OWNER,
    visibility: Literal["private", "shared"] = "private",
    expires_in_seconds: int = 3600,
    state: ConnectionState = "connected",
    enabled_sub_services: list[str] | None = None,
    granted_scopes: list[str] | None = None,
    single: bool | None = True,
) -> ConnectionRecord:
    """An ``oauth`` connection of ``connector_id``; a ``revoked`` one holds no token."""
    now = datetime.now(UTC)
    held = state != "revoked"
    return ConnectionRecord(
        owner=owner,
        visibility=visibility,
        shared_with="*" if visibility == "shared" else None,
        connection_id=connection_id,
        connector_id=connector_id,
        connector_display_name=connector_id.capitalize(),
        way="signin",
        kind="oauth",
        account_identity="user@acme.test",
        enabled_sub_services=enabled_sub_services or ["mail"],
        granted_scopes=granted_scopes or ["mail.read", "mail.send"],
        access_token=SecretStr("access-tok") if held else None,
        refresh_token=SecretStr("refresh-tok") if held else None,
        access_token_expires_at=now + timedelta(seconds=expires_in_seconds),
        state=state,
        grant=ConnectionGrant(issuer=ACME_ISSUER, client_id=VENDOR_CLIENT.client_id),
        single=single,
        created_at=now,
        credential_written_at=now,
    )


def make_form_record(
    *,
    connection_id: str = CID,
    connector_id: str = "widgets",
    owner: str = OWNER,
    visibility: Literal["private", "shared"] = "private",
    enabled_sub_services: list[str] | None = None,
    config_values: dict[str, str] | None = None,
    single: bool | None = True,
) -> ConnectionRecord:
    now = datetime.now(UTC)
    values = config_values if config_values is not None else {"api_key": "k"}
    return ConnectionRecord(
        owner=owner,
        visibility=visibility,
        shared_with="*" if visibility == "shared" else None,
        connection_id=connection_id,
        connector_id=connector_id,
        connector_display_name=connector_id.capitalize(),
        way="key",
        kind="form",
        enabled_sub_services=enabled_sub_services or ["search"],
        config_values={k: SecretStr(v) for k, v in values.items()},
        single=single,
        created_at=now,
        credential_written_at=now,
    )


# -- Fake HTTP client --------------------------------------------------------


class FakeHttpResponse:
    """Minimal httpx.Response stand-in for the OAuth client."""

    def __init__(
        self,
        *,
        status_code: int = 200,
        json_body=None,
        content: bytes = b"",
        raise_on_json: bool = False,
    ) -> None:
        self.status_code = status_code
        self._json = json_body
        self.content = content if content else (b"x" if json_body is None else b"{}")
        self._raise_on_json = raise_on_json

    def json(self):
        if self._raise_on_json:
            raise ValueError("not json")
        return self._json


class FakeHttp:
    """Records posts and returns a queued response (or raises a queued error)."""

    def __init__(self, responses) -> None:
        # responses: list of FakeHttpResponse | Exception, consumed in order.
        self._responses = list(responses)
        self.posts: list[tuple[str, dict]] = []
        # Per-post request headers, in order — so a test can assert the Accept header
        # the token POST carries (RFC 6749 §5.1).
        self.headers: list[dict] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, data=None, timeout=None, headers=None):
        self.posts.append((url, dict(data or {})))
        self.headers.append(dict(headers or {}))
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


@pytest.fixture
def vendor_app(client_store_fake: FakeClientStore) -> FakeClientStore:
    """The ``acme`` connector's vendor app: a manual client row at its declared issuer."""
    client_store_fake.add_row(
        connector_id="acme",
        issuer=ACME_ISSUER,
        client_id=VENDOR_CLIENT.client_id,
        source="manual",
        client_secret=VENDOR_CLIENT.client_secret,
    )
    return client_store_fake


def declared_call(descriptor: ConnectorDescriptor | None = None) -> dict:
    """The ``descriptor`` / ``resolved`` / ``client`` keywords of an OAuth client call for a declared sign-in."""
    desc = descriptor if descriptor is not None else make_oauth_descriptor()
    return {"descriptor": desc, "resolved": authorization._declared(desc), "client": VENDOR_CLIENT}
