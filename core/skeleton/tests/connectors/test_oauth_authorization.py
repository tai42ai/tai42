"""The resolved-authorization seam.

Endpoints, the caller's issuer binding, clients, scopes, the redirect check, grants.
"""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from pydantic import SecretStr
from tai42_contract.connectors.errors import ConnectorClientRequiredError
from tai42_contract.connectors.models import ConnectionGrant, ConnectionRecord
from tai42_contract.errors import ErrorKind, error_kind
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.access_control import management
from tai42_skeleton.access_control.deployment import DEPLOYMENT_PRINCIPAL
from tai42_skeleton.connectors.custom import store as custom_store
from tai42_skeleton.connectors.custom.entry import custom_connector_entry
from tai42_skeleton.connectors.oauth import authorization
from tai42_skeleton.connectors.oauth.authorization import (
    GrantUnservableError,
    NoOAuthWayError,
    OAuthAuthorizationCancelledError,
    OAuthIssuerMismatchError,
    ResolvedAuthorization,
    check_redirect_issuer,
    requested_scopes,
    resolve_authorization,
    resolve_client,
    resolve_for_grant,
)
from tai42_skeleton.connectors.oauth.discovery import OAuthDiscoveryError
from tai42_skeleton.connectors.oauth.registration import RegisteredClient
from tai42_skeleton.connectors.providers import registry

from .client_store_fake import FakeClientStore
from .conftest import (
    ACME_ISSUER,
    CID,
    VENDOR_CLIENT,
    make_discovered_descriptor,
    make_form_stdio_descriptor,
    make_oauth_descriptor,
)
from .custom._records import custom_record
from .oauth_fakes import FakeOAuthServer, Reply

pytestmark = pytest.mark.usefixtures("allow_loopback", "fresh_discovery_cache")


def _two_servers(fake: FakeOAuthServer, order: tuple[str, ...] = ("/b", "/a")) -> str:
    """An MCP server at ``/mcp`` listing the authorization servers at ``order``; returns the MCP URL."""
    mcp = f"{fake.base}/mcp"
    fake.protected_mcp("/mcp", pointer=f"{fake.base}/prm")
    fake.json("/prm", {"resource": mcp, "authorization_servers": [f"{fake.base}{p}" for p in order]})
    for path in order:
        fake.authorization_server(path, revocation_endpoint=f"{fake.base}{path}/revoke")
    return mcp


def _resolved(**overrides) -> ResolvedAuthorization:
    base = {
        "authorization_endpoint": "https://as.example.com/authorize",
        "token_endpoint": "https://as.example.com/token",
        "revocation_endpoint": None,
        "registration_endpoint": None,
        "issuer": "https://as.example.com",
        "resource": "https://mcp.example.com/mcp",
        "challenge_scopes": None,
        "scopes_supported": (),
        "offline_access_supported": False,
        "token_endpoint_auth_methods_supported": None,
        "client_id_document_supported": False,
        "iss_parameter_supported": False,
        "guarded": True,
    }
    base.update(overrides)
    return ResolvedAuthorization(**base)


def _record(*, granted: list[str], wanted: list[str], grant: ConnectionGrant | None = None) -> ConnectionRecord:
    now = datetime.now(UTC)
    return ConnectionRecord(
        connection_id=CID,
        connector_id="remote",
        connector_display_name="Remote",
        single=False,
        credential_written_at=now,
        kind="oauth",
        way="signin",
        owner=DEPLOYMENT_PRINCIPAL,
        account_identity="a@example.com",
        enabled_sub_services=["files"],
        granted_scopes=granted,
        scopes_wanted=wanted,
        access_token=SecretStr("at"),
        state="connected",
        grant=grant,
        created_at=now,
    )


# -- endpoints ------------------------------------------------------------------------


async def test_a_declared_sign_in_resolves_from_its_descriptor_without_discovery():
    resolved = await resolve_authorization(make_oauth_descriptor())
    assert resolved.authorization_endpoint == "https://acme.test/authorize"
    assert resolved.token_endpoint == "https://acme.test/token"
    assert resolved.revocation_endpoint == "https://acme.test/revoke"
    assert resolved.issuer == ACME_ISSUER
    assert resolved.resource is None
    assert not resolved.guarded
    assert not resolved.iss_parameter_supported


async def test_a_connector_with_no_oauth_way_is_refused_by_name():
    descriptor = make_form_stdio_descriptor()
    with pytest.raises(NoOAuthWayError, match=rf"^connector {descriptor.id} has no oauth way$") as info:
        await resolve_authorization(descriptor)
    assert error_kind(info.value) is ErrorKind.BAD_INPUT


async def test_a_grant_of_a_connector_with_no_oauth_way_left_is_unservable():
    with pytest.raises(GrantUnservableError, match="has no oauth way"):
        await resolve_for_grant(
            make_form_stdio_descriptor(), ConnectionGrant(issuer="https://as.example.com", client_id="c-1")
        )


async def test_a_discovered_sign_in_resolves_through_discovery(fake: FakeOAuthServer):
    mcp = _two_servers(fake)
    resolved = await resolve_authorization(make_discovered_descriptor(mcp_url=mcp))
    assert resolved.guarded
    assert resolved.issuer == f"{fake.base}/b"
    assert resolved.token_endpoint == f"{fake.base}/b/token"
    assert resolved.resource == mcp


# -- the caller's issuer binding -------------------------------------------------------


async def test_a_bound_issuer_chooses_its_server_even_listed_second(fake: FakeOAuthServer):
    mcp = _two_servers(fake)
    resolved = await resolve_authorization(make_discovered_descriptor(mcp_url=mcp), bound_issuer=f"{fake.base}/a")
    assert resolved.issuer == f"{fake.base}/a"
    assert resolved.token_endpoint == f"{fake.base}/a/token"


async def test_a_bound_issuer_that_differs_by_a_trailing_slash_does_not_match(fake: FakeOAuthServer):
    mcp = _two_servers(fake)
    with pytest.raises(OAuthDiscoveryError) as info:
        await resolve_authorization(make_discovered_descriptor(mcp_url=mcp), bound_issuer=f"{fake.base}/a/")
    assert info.value.step == "issuer-mismatch"


async def test_a_bound_issuer_the_server_does_not_list(fake: FakeOAuthServer):
    mcp = _two_servers(fake)
    with pytest.raises(OAuthDiscoveryError) as info:
        await resolve_authorization(make_discovered_descriptor(mcp_url=mcp), bound_issuer=f"{fake.base}/c")
    assert info.value.step == "issuer-mismatch"


# -- clients --------------------------------------------------------------------------


async def test_the_vendor_app_of_a_declared_sign_in(vendor_app):
    descriptor = make_oauth_descriptor()
    client = await resolve_client(
        descriptor, authorization._declared(descriptor), redirect_uri=CALLBACK, origin="https://app.example.com"
    )
    assert client.client_id == VENDOR_CLIENT.client_id
    assert client.client_secret == VENDOR_CLIENT.client_secret
    assert client.source == "manual"
    assert str(VENDOR_CLIENT.client_secret) not in repr(client)


async def test_a_declared_sign_in_with_no_vendor_app_needs_one(client_store_fake: FakeClientStore):
    descriptor = make_oauth_descriptor()
    with pytest.raises(ConnectorClientRequiredError) as info:
        await resolve_client(
            descriptor, authorization._declared(descriptor), redirect_uri=CALLBACK, origin="https://app.example.com"
        )
    assert info.value.connector_id == "acme"


async def test_a_grant_issued_to_another_client_is_not_served_by_the_vendor_app(vendor_app):
    descriptor = make_oauth_descriptor()
    with pytest.raises(ConnectorClientRequiredError):
        await resolve_client(descriptor, authorization._declared(descriptor), client_id="stored-1")


# -- stored clients and the client-identity document ------------------------------------

ISSUER = "https://as.example.com"
ORIGIN = "https://app.example.com"
CALLBACK = "https://app.example.com/oauth-bridge.html"
DOCUMENT = "https://app.example.com/oauth/client-metadata.json"


@pytest.fixture
def document_origins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CONNECTORS_REDIRECT_URI_ALLOWLIST", f"{ORIGIN},http://localhost:5173,https://b.example.com")
    reset_all_settings()


def _registering(fake: FakeOAuthServer, *, client_id: str = "dyn-new", **overrides) -> ResolvedAuthorization:
    fake.route("POST", "/register", Reply(status=201, body={"client_id": client_id, "client_secret": "dyn-secret"}))
    return _resolved(registration_endpoint=f"{fake.base}/register", **overrides)


async def _flow_client(resolved: ResolvedAuthorization, *, origin: str = ORIGIN, redirect_uri: str = CALLBACK):
    return await resolve_client(make_discovered_descriptor(), resolved, redirect_uri=redirect_uri, origin=origin)


async def test_the_manual_client_of_the_issuer(client_store_fake: FakeClientStore):
    row = client_store_fake.add_row(connector_id="remote", issuer=ISSUER, client_id="app", source="manual")
    client = await _flow_client(_resolved())
    assert (client.client_id, client.client_secret, client.source, client.client_row_id) == (
        "app",
        "stored-secret",
        "manual",
        row.client_row_id,
    )


async def test_the_document_is_chosen_ahead_of_a_dynamic_row_and_of_registering(
    fake: FakeOAuthServer, client_store_fake: FakeClientStore, document_origins
):
    client_store_fake.add_row(
        connector_id="remote", issuer=ISSUER, client_id="dyn", source="dynamic", redirect_uri=CALLBACK
    )
    client = await _flow_client(_registering(fake, client_id_document_supported=True))
    assert (client.client_id, client.client_secret, client.auth_method, client.source) == (
        DOCUMENT,
        None,
        "none",
        "document",
    )
    assert client.client_row_id is None
    assert fake.requests_to("/register") == []
    assert "add_dynamic" not in client_store_fake.calls


async def test_a_manual_row_wins_over_the_document(client_store_fake: FakeClientStore, document_origins):
    client_store_fake.add_row(connector_id="remote", issuer=ISSUER, client_id="app", source="manual")
    client = await _flow_client(_resolved(client_id_document_supported=True))
    assert client.source == "manual"


@pytest.mark.parametrize(
    ("supported", "origin", "setting"),
    [
        (False, ORIGIN, "true"),
        (True, "http://localhost:5173", "true"),
        (True, "https://unlisted.example.com", "true"),
        (True, ORIGIN, "false"),
    ],
    ids=["server-does-not-advertise", "http-origin", "origin-not-allow-listed", "setting-off"],
)
async def test_without_the_document_the_flow_falls_through_to_dynamic(
    client_store_fake: FakeClientStore,
    document_origins,
    monkeypatch: pytest.MonkeyPatch,
    supported: bool,
    origin: str,
    setting: str,
):
    monkeypatch.setenv("CONNECTORS_CLIENT_ID_DOCUMENT", setting)
    reset_all_settings()
    redirect_uri = f"{origin}/oauth-bridge.html"
    client_store_fake.add_row(
        connector_id="remote", issuer=ISSUER, client_id="dyn", source="dynamic", redirect_uri=redirect_uri
    )
    client = await _flow_client(
        _resolved(client_id_document_supported=supported), origin=origin, redirect_uri=redirect_uri
    )
    assert (client.client_id, client.source) == ("dyn", "dynamic")


async def test_a_dynamic_hit_registers_nothing(fake: FakeOAuthServer, client_store_fake: FakeClientStore):
    client_store_fake.add_row(
        connector_id="remote", issuer=ISSUER, client_id="dyn", source="dynamic", redirect_uri=CALLBACK
    )
    client = await _flow_client(_registering(fake))
    assert client.client_id == "dyn"
    assert fake.requests_to("/register") == []


async def test_a_dynamic_miss_registers_once_and_stores(fake: FakeOAuthServer, client_store_fake: FakeClientStore):
    client = await _flow_client(_registering(fake))
    assert (client.client_id, client.client_secret, client.source) == ("dyn-new", "dyn-secret", "dynamic")
    (stored,) = client_store_fake.rows
    assert (stored.client_id, stored.issuer, stored.redirect_uri, stored.source) == (
        "dyn-new",
        ISSUER,
        CALLBACK,
        "dynamic",
    )
    assert client.client_row_id == stored.client_row_id
    (request,) = fake.requests_to("/register", "POST")
    assert request.json["redirect_uris"] == [CALLBACK]
    again = await _flow_client(_registering(fake, client_id="never-used"))
    assert again.client_id == "dyn-new"
    assert len(fake.requests_to("/register")) == 1


async def test_a_second_origin_registers_a_second_client_and_leaves_the_first(
    fake: FakeOAuthServer, client_store_fake: FakeClientStore
):
    first = await _flow_client(_registering(fake, client_id="dyn-a"))
    second_callback = "https://b.example.com/oauth-bridge.html"
    second = await _flow_client(
        _registering(fake, client_id="dyn-b"), origin="https://b.example.com", redirect_uri=second_callback
    )
    assert (first.client_id, second.client_id) == ("dyn-a", "dyn-b")
    assert sorted((row.client_id, row.redirect_uri) for row in client_store_fake.rows) == [
        ("dyn-a", CALLBACK),
        ("dyn-b", second_callback),
    ]
    assert not any(row.dead for row in client_store_fake.rows)


async def test_no_registration_endpoint_and_no_client_needs_one(client_store_fake: FakeClientStore):
    with pytest.raises(ConnectorClientRequiredError) as info:
        await _flow_client(_resolved())
    assert info.value.connector_id == "remote"
    assert error_kind(info.value) is ErrorKind.UNAVAILABLE


async def test_another_issuers_manual_client_is_never_used(client_store_fake: FakeClientStore):
    client_store_fake.add_row(
        connector_id="remote", issuer="https://other-as.example.com", client_id="app", source="manual"
    )
    with pytest.raises(ConnectorClientRequiredError):
        await _flow_client(_resolved())


async def test_a_grant_whose_client_is_the_document_resolves_with_no_store_read(
    client_store_fake: FakeClientStore, document_origins
):
    client = await resolve_client(make_discovered_descriptor(), _resolved(), client_id=DOCUMENT)
    assert (client.client_id, client.source, client.auth_method) == (DOCUMENT, "document", "none")
    assert client_store_fake.calls == []


@pytest.mark.parametrize("change", ["setting-off", "origin-left-the-allow-list"])
async def test_a_document_grant_stops_resolving_when_the_document_is_no_longer_served(
    client_store_fake: FakeClientStore, document_origins, monkeypatch: pytest.MonkeyPatch, change: str
):
    if change == "setting-off":
        monkeypatch.setenv("CONNECTORS_CLIENT_ID_DOCUMENT", "false")
    else:
        monkeypatch.setenv("CONNECTORS_REDIRECT_URI_ALLOWLIST", "https://b.example.com")
    reset_all_settings()
    with pytest.raises(ConnectorClientRequiredError):
        await resolve_client(make_discovered_descriptor(), _resolved(), client_id=DOCUMENT)


async def test_a_grant_lookup_hit(client_store_fake: FakeClientStore):
    client_store_fake.add_row(connector_id="remote", issuer=ISSUER, client_id="dyn", source="dynamic")
    client = await resolve_client(make_discovered_descriptor(), _resolved(), client_id="dyn")
    assert (client.client_id, client.source) == ("dyn", "dynamic")


async def test_a_grant_lookup_ignores_the_redirect_uri(client_store_fake: FakeClientStore):
    client_store_fake.add_row(
        connector_id="remote", issuer=ISSUER, client_id="dyn", source="dynamic", redirect_uri=CALLBACK
    )
    client = await resolve_client(
        make_discovered_descriptor(), _resolved(), client_id="dyn", redirect_uri="https://b.example.com/cb"
    )
    assert client.client_id == "dyn"


@pytest.mark.parametrize("state", ["missing", "dead", "other-issuer"])
async def test_a_grant_whose_row_is_missing_or_dead_needs_a_client(client_store_fake: FakeClientStore, state: str):
    if state == "dead":
        client_store_fake.add_row(connector_id="remote", issuer=ISSUER, client_id="dyn", source="dynamic", dead=True)
    elif state == "other-issuer":
        client_store_fake.add_row(
            connector_id="remote", issuer="https://other-as.example.com", client_id="dyn", source="dynamic"
        )
    with pytest.raises(ConnectorClientRequiredError):
        await resolve_client(make_discovered_descriptor(), _resolved(), client_id="dyn")


async def test_neither_a_client_id_nor_a_redirect_uri_needs_a_client(client_store_fake: FakeClientStore):
    with pytest.raises(ConnectorClientRequiredError):
        await resolve_client(make_discovered_descriptor(), _resolved())
    assert client_store_fake.calls == []


async def test_a_stored_client_provider_without_an_issuer_needs_a_client(client_store_fake: FakeClientStore):
    with pytest.raises(ConnectorClientRequiredError):
        await resolve_client(make_discovered_descriptor(), _resolved(issuer=None), redirect_uri=CALLBACK, origin=ORIGIN)


# -- scopes ---------------------------------------------------------------------------


def test_descriptor_scopes_are_sent_unchanged_even_when_the_server_lists_offline_access():
    descriptor = make_discovered_descriptor(scopes=["files.read"])
    resolved = _resolved(challenge_scopes=("x",), scopes_supported=("y",), offline_access_supported=True)
    assert requested_scopes(descriptor, ["files"], resolved) == ["files.read"]


def test_with_none_in_the_descriptor_the_challenge_wins_over_the_document():
    resolved = _resolved(challenge_scopes=("a", "b"), scopes_supported=("c",))
    assert requested_scopes(make_discovered_descriptor(), ["files"], resolved) == ["a", "b"]


def test_the_documents_scopes_supported_when_the_challenge_named_none():
    resolved = _resolved(scopes_supported=("c", "d"))
    assert requested_scopes(make_discovered_descriptor(), ["files"], resolved) == ["c", "d"]


def test_discovered_scopes_gain_offline_access_only_when_the_server_lists_it():
    listed = _resolved(scopes_supported=("c",), offline_access_supported=True)
    assert requested_scopes(make_discovered_descriptor(), ["files"], listed) == ["c", "offline_access"]
    unlisted = _resolved(scopes_supported=("c",), offline_access_supported=False)
    assert requested_scopes(make_discovered_descriptor(), ["files"], unlisted) == ["c"]


def test_no_scopes_anywhere_means_no_scope_at_all():
    resolved = _resolved(offline_access_supported=True)
    assert requested_scopes(make_discovered_descriptor(), ["files"], resolved) == []


def test_a_reconnect_asks_for_the_union_with_the_granted_and_wanted_scopes():
    resolved = _resolved(challenge_scopes=("a",))
    record = _record(granted=["b", "a"], wanted=["c"])
    assert requested_scopes(make_discovered_descriptor(), ["files"], resolved, record=record) == ["a", "b", "c"]


def test_a_declared_reconnect_keeps_earlier_permissions():
    descriptor = make_oauth_descriptor()
    record = _record(granted=["cal.read"], wanted=[])
    scopes = requested_scopes(descriptor, ["mail"], authorization._declared(descriptor), record=record)
    assert scopes == ["mail.read", "mail.send", "cal.read"]


# -- the issuer check on the login redirect -------------------------------------------


@pytest.mark.parametrize(
    ("supported", "iss", "accepted"),
    [
        (True, "https://as.example.com", True),
        (True, "https://other.example.com", False),
        (True, None, False),
        (False, "https://other.example.com", False),
        (False, "https://as.example.com", True),
        (False, None, True),
    ],
)
def test_the_redirect_issuer_table(supported: bool, iss: str | None, accepted: bool):
    def check() -> None:
        check_redirect_issuer(recorded_issuer="https://as.example.com", iss_required=supported, iss=iss)

    if accepted:
        check()
    else:
        with pytest.raises(OAuthIssuerMismatchError):
            check()


@pytest.mark.parametrize("iss", ["https://as.example.com/", "https://AS.example.com", "https://as.example.com:443"])
def test_a_redirect_issuer_that_differs_in_any_way_is_rejected(iss: str):
    with pytest.raises(OAuthIssuerMismatchError):
        check_redirect_issuer(recorded_issuer="https://as.example.com", iss_required=False, iss=iss)


def test_the_redirect_error_kinds():
    assert error_kind(OAuthIssuerMismatchError("x")) is ErrorKind.UNAUTHORIZED
    assert error_kind(OAuthAuthorizationCancelledError("x")) is ErrorKind.CANCELLED


# -- grants -------------------------------------------------------------------------


async def test_a_grant_from_a_listed_issuer_is_served_there_with_its_resource(fake: FakeOAuthServer):
    mcp = _two_servers(fake)
    grant = ConnectionGrant(issuer=f"{fake.base}/a", resource="https://r.example.com", client_id="c-1")
    target = await resolve_for_grant(make_discovered_descriptor(mcp_url=mcp), grant)
    assert target.resolved.issuer == f"{fake.base}/a"
    assert target.resource == "https://r.example.com"
    assert target.client_id == "c-1"


async def test_an_unpinned_server_that_no_longer_lists_the_grants_issuer(fake: FakeOAuthServer):
    mcp = _two_servers(fake, order=("/b",))
    grant = ConnectionGrant(issuer=f"{fake.base}/a")
    with pytest.raises(GrantUnservableError, match="no longer lists"):
        await resolve_for_grant(make_discovered_descriptor(mcp_url=mcp), grant)


async def test_a_grant_the_cached_list_lacks_is_served_when_the_server_lists_its_issuer_now(fake: FakeOAuthServer):
    mcp = _two_servers(fake, order=("/b",))
    descriptor = make_discovered_descriptor(mcp_url=mcp)
    await resolve_authorization(descriptor)
    _two_servers(fake, order=("/a",))
    target = await resolve_for_grant(descriptor, ConnectionGrant(issuer=f"{fake.base}/a"))
    assert target.resolved.issuer == f"{fake.base}/a"


async def test_a_listed_issuer_whose_metadata_names_another_leaves_the_grant_to_be_tried_again(fake: FakeOAuthServer):
    mcp = _two_servers(fake)
    fake.authorization_server("/a", issuer="https://other-as.example.com")
    with pytest.raises(OAuthDiscoveryError, match=r"https://other-as\.example\.com") as info:
        await resolve_for_grant(
            make_discovered_descriptor(mcp_url=mcp), ConnectionGrant(issuer=f"{fake.base}/a", client_id="c-1")
        )
    assert info.value.step == "authorization-server-metadata"


async def test_a_grant_of_another_issuer_under_a_declared_sign_in_is_unservable():
    grant = ConnectionGrant(issuer="https://other-as.example.com")
    with pytest.raises(GrantUnservableError, match="declares the issuer"):
        await resolve_for_grant(make_oauth_descriptor(), grant)


async def test_a_grant_under_a_declared_sign_in_is_served_the_declared_way():
    grant = ConnectionGrant(issuer=ACME_ISSUER, resource="https://r.example.com", client_id=VENDOR_CLIENT.client_id)
    target = await resolve_for_grant(make_oauth_descriptor(), grant)
    assert not target.resolved.guarded
    assert target.resource is None
    assert target.client_id == VENDOR_CLIENT.client_id


async def test_a_record_with_no_grant_resolves_at_the_first_listed_server(fake: FakeOAuthServer):
    mcp = _two_servers(fake)
    target = await resolve_for_grant(make_discovered_descriptor(mcp_url=mcp), None)
    assert target.resolved.issuer == f"{fake.base}/b"
    assert target.resource is None
    assert target.client_id is None


def test_grant_for_records_where_and_with_which_client_a_login_was_made():
    stored = authorization.ResolvedClient(client_id="d-1", client_secret=None, auth_method="none", source="document")
    assert authorization.grant_for(_resolved(), stored) == ConnectionGrant(
        issuer="https://as.example.com", resource="https://mcp.example.com/mcp", client_id="d-1"
    )
    declared = make_oauth_descriptor()
    assert authorization.grant_for(authorization._declared(declared), VENDOR_CLIENT) == ConnectionGrant(
        issuer=ACME_ISSUER, resource=None, client_id=VENDOR_CLIENT.client_id
    )


# -- the client of the grant a reconnect renews ----------------------------------------


async def test_a_reconnect_keeps_the_client_its_grant_was_issued_to(client_store_fake: FakeClientStore):
    issuer = "https://as.example.com"
    await client_store_fake.add_dynamic(
        "remote",
        issuer,
        RegisteredClient(
            client_id="held", client_secret=None, auth_method="none", secret_expires_at=None, redirect_uri=CALLBACK
        ),
    )
    await client_store_fake.put_manual("remote", issuer, "app", "s", "client_secret_post")
    descriptor = make_discovered_descriptor()

    async def client_of(grant: ConnectionGrant | None) -> str:
        record = _record(granted=[], wanted=[], grant=grant)
        found = await resolve_client(descriptor, _resolved(), redirect_uri=CALLBACK, origin=ORIGIN, record=record)
        return found.client_id

    assert await client_of(ConnectionGrant(issuer=issuer, client_id="held")) == "held"
    assert await client_of(None) == "app"
    assert await client_of(ConnectionGrant(issuer="https://other-as.example.com", client_id="held")) == "app"
    assert await client_of(ConnectionGrant(issuer=issuer, client_id="gone")) == "app"


HELD = ConnectionGrant(issuer="https://as.example.com", client_id="held")


async def _reconnect_client(resolved: ResolvedAuthorization, record: ConnectionRecord):
    """The client a reconnect of ``record`` signs in with, asking for every scope it is to ask for."""
    descriptor = make_discovered_descriptor()
    return await resolve_client(
        descriptor,
        resolved,
        redirect_uri=CALLBACK,
        origin=ORIGIN,
        scopes=requested_scopes(descriptor, ["files"], resolved, record=record),
        record=record,
    )


def _registered_scopes(fake: FakeOAuthServer) -> list[str]:
    return [request.json["scope"] for request in fake.requests_to("/register", "POST")]


def _hold_a_registered_client(store: FakeClientStore, **row) -> None:
    store.add_row(
        connector_id="remote", issuer=HELD.issuer, client_id="held", source="dynamic", redirect_uri=CALLBACK, **row
    )


async def test_a_reconnect_for_a_further_scope_registers_a_client_with_it(
    fake: FakeOAuthServer, client_store_fake: FakeClientStore
):
    _hold_a_registered_client(client_store_fake)
    resolved = _registering(fake, challenge_scopes=("files.read",))
    asking = _record(granted=["files.read"], wanted=["files.write"], grant=HELD)
    client = await _reconnect_client(resolved, asking)
    assert client.client_id == "dyn-new"
    assert _registered_scopes(fake) == ["files.read files.write"]

    # The scope granted, the next reconnect keeps the client that was registered with it.
    answered = _record(
        granted=["files.read", "files.write"],
        wanted=[],
        grant=ConnectionGrant(issuer=HELD.issuer, client_id=client.client_id),
    )
    assert (await _reconnect_client(resolved, answered)).client_id == "dyn-new"
    assert len(_registered_scopes(fake)) == 1


async def test_a_reconnect_whose_own_client_is_gone_uses_another_only_for_the_connectors_scopes(
    fake: FakeOAuthServer, client_store_fake: FakeClientStore
):
    _hold_a_registered_client(client_store_fake, dead=True)
    client_store_fake.add_row(
        connector_id="remote", issuer=HELD.issuer, client_id="other", source="dynamic", redirect_uri=CALLBACK
    )
    resolved = _registering(fake, challenge_scopes=("files.read",))
    within = _record(granted=["files.read"], wanted=[], grant=HELD)
    assert (await _reconnect_client(resolved, within)).client_id == "other"
    beyond = _record(granted=["files.read", "files.write"], wanted=[], grant=HELD)
    assert (await _reconnect_client(resolved, beyond)).client_id == "dyn-new"
    assert _registered_scopes(fake) == ["files.read files.write"]


async def test_a_reconnect_for_a_further_scope_keeps_a_client_set_by_hand(
    fake: FakeOAuthServer, client_store_fake: FakeClientStore
):
    client_store_fake.add_row(connector_id="remote", issuer=HELD.issuer, client_id="app", source="manual")
    _hold_a_registered_client(client_store_fake)
    asking = _record(granted=["files.read"], wanted=["files.write"], grant=HELD)
    assert (await _reconnect_client(_registering(fake), asking)).client_id == "app"
    assert _registered_scopes(fake) == []


async def test_a_reconnect_for_a_further_scope_keeps_the_client_document(
    fake: FakeOAuthServer, client_store_fake: FakeClientStore, document_origins
):
    _hold_a_registered_client(client_store_fake)
    asking = _record(granted=["files.read"], wanted=["files.write"], grant=HELD)
    client = await _reconnect_client(_registering(fake, client_id_document_supported=True), asking)
    assert client.client_id == DOCUMENT
    assert _registered_scopes(fake) == []


async def test_a_flow_with_no_client_names_the_service_and_who_sets_one(client_store_fake: FakeClientStore):
    with pytest.raises(ConnectorClientRequiredError) as info:
        await resolve_client(make_discovered_descriptor(), _resolved(), redirect_uri=CALLBACK, origin=ORIGIN)
    assert str(info.value) == (
        "the sign-in at https://as.example.com needs client credentials: an administrator sets them on the connector"
    )


@pytest.mark.parametrize(
    ("names", "shown"), [({"alice": "Alice A."}, "Alice A."), ({}, "alice")], ids=["named", "gone"]
)
async def test_a_flow_with_no_client_of_a_custom_connector_names_its_owner(
    monkeypatch: pytest.MonkeyPatch, client_store_fake: FakeClientStore, names: dict[str, str], shown: str
):
    record = custom_record()

    async def display_name(principal: str) -> str:
        return names[principal]

    monkeypatch.setattr(management, "principal_display_name", display_name)
    monkeypatch.setattr(custom_store, "read_custom_connector", AsyncMock(return_value=record))
    descriptor = make_discovered_descriptor(connector_id=record.connector_id)
    with registry.registrations_fresh():
        registry.hold_custom_connectors([custom_connector_entry(record)])
        with pytest.raises(ConnectorClientRequiredError) as info:
            await resolve_client(descriptor, _resolved(), redirect_uri=CALLBACK, origin=ORIGIN)
    assert str(info.value) == (
        f"the sign-in at https://as.example.com needs client credentials: {shown} sets them on the connector"
    )
