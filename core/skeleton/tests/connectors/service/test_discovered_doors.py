"""The connection doors for a discovered sign-in, against a loopback protocol fixture that records every request.

Authorize start, code exchange (with the redirect issuer check), the grant on the record, reconnect
inheritance, disconnect and the orphan revoke; the vendor app's issuer and the URL guard at each door.
"""

from __future__ import annotations

from datetime import UTC, datetime
from urllib.parse import parse_qs, urlparse

import pytest
from pydantic import SecretStr
from tai42_contract.connectors.errors import ConnectorClientRequiredError
from tai42_contract.connectors.models import ConnectionGrant, ConnectionRecord
from tai42_contract.connectors.service import ConnectionConflictError, FlowOperation, StartConnectResult
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.access_control.deployment import DEPLOYMENT_PRINCIPAL
from tai42_skeleton.connectors.oauth import authorization, discovery
from tai42_skeleton.connectors.oauth import client as oauth_client
from tai42_skeleton.connectors.oauth.authorization import OAuthAuthorizationCancelledError, OAuthIssuerMismatchError
from tai42_skeleton.connectors.oauth.client import RedirectUriNotAllowedError
from tai42_skeleton.connectors.oauth.discovery import OAuthDiscoveryError
from tai42_skeleton.connectors.oauth.state import OAuthFlowState
from tai42_skeleton.connectors.service.connection_service import making
from tai42_skeleton.connectors.service.connection_service.complete import complete_connect
from tai42_skeleton.connectors.service.connection_service.disconnect import disconnect
from tai42_skeleton.connectors.service.connection_service.start import start_connect, start_reconnect
from tai42_skeleton.connectors.store import client_store

from ..client_store_fake import FakeClientStore
from ..conftest import ACME_ISSUER, CID, VENDOR_CLIENT, make_discovered_descriptor
from ..oauth_fakes import FakeOAuthServer, Reply
from .conftest import ORIGIN, REDIRECT, install_in_place

APP_ID = "remote-app-id"
SECRET = "remote-app-secret"


pytestmark = pytest.mark.usefixtures("allow_loopback", "fresh_discovery_cache")


def _publish(fake: FakeOAuthServer, servers: tuple[str, ...] = ("/a",), **metadata) -> str:
    """An MCP server at ``/mcp`` listing ``servers``, each with a token and a revocation endpoint."""
    mcp = f"{fake.base}/mcp"
    fake.protected_mcp("/mcp", pointer=f"{fake.base}/prm", scope="files.read")
    fake.json("/prm", {"resource": mcp, "authorization_servers": [f"{fake.base}{p}" for p in servers]})
    for path in servers:
        fake.authorization_server(
            path,
            **{
                "revocation_endpoint": f"{fake.base}{path}/revoke",
                "scopes_supported": ["files.read", "offline_access"],
                **metadata,
            },
        )
    return mcp


async def _vendor_app(store: FakeClientStore | client_store.ConnectorClientStore, issuer: str) -> None:
    """Set the ``remote`` connector's vendor app at ``issuer``."""
    await store.put_manual("remote", issuer, APP_ID, SECRET, "client_secret_post")


def _connect_args(origin: str = ORIGIN) -> dict:
    return {
        "owner": DEPLOYMENT_PRINCIPAL,
        "connector_id": "remote",
        "way": "signin",
        "fields": {},
        "return_url": "/x",
        "origin": origin,
    }


async def _start(origin: str = ORIGIN) -> StartConnectResult:
    result = await start_connect(**_connect_args(origin))
    assert isinstance(result, StartConnectResult)
    return result


def _no_secret_sent(fake: FakeOAuthServer) -> None:
    for request in fake.received:
        assert SECRET.encode() not in request.body
        assert all(SECRET not in value for value in request.headers.values())


def _token_and_revoke_requests(fake: FakeOAuthServer) -> list[str]:
    return [r.path for r in fake.received if r.path.endswith(("/token", "/revoke"))]


def _flow(descriptor_id: str, *, issuer: str, resource: str | None, **overrides) -> OAuthFlowState:
    base = {
        "flow_id": "ffffffff-ffff-4fff-8fff-ffffffffffff",
        "connector_id": descriptor_id,
        "owner": DEPLOYMENT_PRINCIPAL,
        "way": "signin",
        "requested_scopes": ["files.read"],
        "enabled_sub_services": ["files"],
        "pkce_verifier": "verifier",
        "return_url": "/connections",
        "redirect_uri": REDIRECT,
        "operation": FlowOperation.CONNECT,
        "issuer": issuer,
        "resource": resource,
        "client_id": APP_ID,
    }
    base.update(overrides)
    return OAuthFlowState(**base)


def _record(*, grant: ConnectionGrant | None, refresh_token: str | None = "old-rt", connector_id: str = "remote"):
    now = datetime.now(UTC)
    return ConnectionRecord(
        connection_id=CID,
        connector_id=connector_id,
        connector_display_name="Remote",
        kind="oauth",
        way="signin",
        owner=DEPLOYMENT_PRINCIPAL,
        account_identity="a@example.com",
        enabled_sub_services=["files"],
        granted_scopes=["files.read"],
        scopes_wanted=["files.write"],
        access_token=SecretStr("old-at"),
        refresh_token=SecretStr(refresh_token) if refresh_token else None,
        state="connected",
        single=True,
        grant=grant,
        created_at=now,
        credential_written_at=now,
    )


# -- authorize start ------------------------------------------------------------------


async def test_start_records_the_discovered_facts_and_builds_the_url_from_them(
    harness, fake: FakeOAuthServer, client_store_fake: FakeClientStore
):
    _, _, flows, _, _ = harness
    mcp = _publish(fake, authorization_response_iss_parameter_supported=True)
    issuer = f"{fake.base}/a"
    install_in_place(make_discovered_descriptor(mcp_url=mcp))
    await _vendor_app(client_store_fake, issuer)
    result = await _start()
    flow = flows[result.flow_id]
    assert flow.issuer == issuer
    assert flow.resource == mcp
    assert flow.client_id == APP_ID
    assert flow.iss_required
    assert flow.requested_scopes == ["files.read", "offline_access"]
    url = urlparse(result.authorize_url)
    assert f"{url.scheme}://{url.netloc}{url.path}" == f"{issuer}/authorize"
    query = parse_qs(url.query)
    assert query["resource"] == [mcp]
    assert query["client_id"] == [APP_ID]
    assert query["scope"] == ["files.read offline_access"]
    _no_secret_sent(fake)


async def test_a_stored_client_flow_whose_callback_is_refused_stops_before_discovery_and_storage(
    harness, fake: FakeOAuthServer, monkeypatch
):
    _, _, flows, events, _ = harness
    monkeypatch.setenv("CONNECTORS_REDIRECT_URI_ALLOWLIST", "http://intranet.example.com")
    reset_all_settings()
    install_in_place(make_discovered_descriptor(mcp_url=_publish(fake)))
    with pytest.raises(RedirectUriNotAllowedError):
        await start_connect(**_connect_args("http://intranet.example.com"))
    assert fake.received == []
    assert flows == {}
    assert events["state_put"] == []


async def test_a_connector_with_no_vendor_app_and_no_registration_needs_one(harness, fake: FakeOAuthServer):
    _, _, flows, _, _ = harness
    install_in_place(make_discovered_descriptor(mcp_url=_publish(fake)))
    with pytest.raises(ConnectorClientRequiredError):
        await start_connect(**_connect_args())
    assert flows == {}


async def test_a_sign_in_starts_with_the_registration_its_service_turned_on_since_it_was_read(
    harness, fake: FakeOAuthServer
):
    descriptor = make_discovered_descriptor(mcp_url=_publish(fake))
    install_in_place(descriptor)
    await authorization.resolve_authorization(descriptor)
    _publish(fake, registration_endpoint=f"{fake.base}/register")
    fake.route("POST", "/register", Reply(status=201, body={"client_id": "registered", "client_secret": "s"}))
    asked = parse_qs(urlparse((await _start()).authorize_url).query)
    assert asked["client_id"] == ["registered"]


async def test_a_vendor_app_issuer_the_server_does_not_list_fails_the_start_and_sends_nothing(
    harness, fake: FakeOAuthServer, client_store_fake: FakeClientStore
):
    _, _, flows, _, _ = harness
    install_in_place(make_discovered_descriptor(mcp_url=_publish(fake)))
    await _vendor_app(client_store_fake, f"{fake.base}/b")
    with pytest.raises(OAuthDiscoveryError) as info:
        await start_connect(**_connect_args())
    assert info.value.step == "issuer-mismatch"
    assert flows == {}
    assert _token_and_revoke_requests(fake) == []
    _no_secret_sent(fake)


# -- code exchange ------------------------------------------------------------------


async def _started(harness, fake: FakeOAuthServer, **publish) -> tuple[str, str]:
    """Start a flow with the vendor app at server ``/a``; returns ``(flow_id, issuer)``."""
    store = client_store.active_client_store()
    mcp = _publish(fake, **publish)
    issuer = f"{fake.base}/a"
    install_in_place(make_discovered_descriptor(mcp_url=mcp))
    await _vendor_app(store, issuer)
    result = await _start()
    return result.flow_id, issuer


async def test_complete_exchanges_the_code_at_the_logins_server_with_its_resource(harness, fake: FakeOAuthServer):
    flow_id, issuer = await _started(harness, fake)
    fake.route("POST", "/a/token", Reply(body={"access_token": "new-at", "scope": "files.read"}))
    result = await complete_connect(flow_id=flow_id, code="the-code", iss=issuer)
    assert result.connection_id
    (token_request,) = fake.requests_to("/a/token")
    form = token_request.form
    assert form["code"] == "the-code"
    assert form["resource"] == f"{fake.base}/mcp"
    assert form["client_id"] == APP_ID
    assert form["client_secret"] == SECRET


async def test_complete_persists_the_grant_on_the_record(harness, fake: FakeOAuthServer):
    records, _, _, _, _ = harness
    flow_id, issuer = await _started(harness, fake)
    fake.route("POST", "/a/token", Reply(body={"access_token": "new-at"}))
    result = await complete_connect(flow_id=flow_id, code="c", iss=issuer)
    record = records[result.connection_id]
    assert record.grant == ConnectionGrant(issuer=issuer, resource=f"{fake.base}/mcp", client_id=APP_ID)
    assert record.refresh_token is None
    assert record.access_token_expires_at is None


@pytest.mark.parametrize(
    ("supported", "iss_suffix", "accepted"),
    [
        (True, "", True),
        (True, "/other", False),
        (True, None, False),
        (False, "/other", False),
        (False, "", True),
        (False, None, True),
    ],
)
async def test_the_redirect_issuer_table_decides_before_any_token_request(
    harness, fake: FakeOAuthServer, supported: bool, iss_suffix: str | None, accepted: bool
):
    flow_id, issuer = await _started(harness, fake, authorization_response_iss_parameter_supported=supported)
    fake.route("POST", "/a/token", Reply(body={"access_token": "new-at", "refresh_token": "rt"}))
    iss = None if iss_suffix is None else f"{issuer}{iss_suffix}"
    if accepted:
        await complete_connect(flow_id=flow_id, code="c", iss=iss)
        assert len(fake.requests_to("/a/token")) == 1
    else:
        with pytest.raises(OAuthIssuerMismatchError):
            await complete_connect(flow_id=flow_id, code="c", iss=iss)
        assert fake.requests_to("/a/token") == []


@pytest.mark.parametrize("variant", ["trailing-slash", "case"])
async def test_an_iss_that_differs_in_any_way_is_rejected(harness, fake: FakeOAuthServer, variant: str):
    # A default port is covered on the comparison itself (the fixture listens on a random port).
    flow_id, issuer = await _started(harness, fake, authorization_response_iss_parameter_supported=True)
    iss = {"trailing-slash": f"{issuer}/", "case": issuer.replace("http://", "HTTP://")}[variant]
    with pytest.raises(OAuthIssuerMismatchError):
        await complete_connect(flow_id=flow_id, code="c", iss=iss)
    assert fake.requests_to("/a/token") == []


async def test_an_error_answer_with_a_wrong_iss_is_an_issuer_mismatch_and_the_flow_is_spent(
    harness, fake: FakeOAuthServer
):
    _, _, flows, _, _ = harness
    flow_id, issuer = await _started(harness, fake, authorization_response_iss_parameter_supported=True)
    with pytest.raises(OAuthIssuerMismatchError) as info:
        await complete_connect(flow_id=flow_id, code=None, iss=f"{issuer}/x", error="access_denied")
    assert "access_denied" not in str(info.value)
    assert flow_id not in flows


async def test_an_error_answer_with_the_right_iss_is_cancelled(harness, fake: FakeOAuthServer):
    flow_id, issuer = await _started(harness, fake, authorization_response_iss_parameter_supported=True)
    with pytest.raises(OAuthAuthorizationCancelledError):
        await complete_connect(flow_id=flow_id, code=None, iss=issuer, error="access_denied")
    assert fake.requests_to("/a/token") == []


@pytest.mark.parametrize("iss", [None, ACME_ISSUER])
async def test_a_declared_flow_completes_with_and_without_an_iss(harness, monkeypatch, iss):
    _, _, flows, _, _ = harness
    flow = _flow(
        "acme", issuer=ACME_ISSUER, resource=None, client_id=VENDOR_CLIENT.client_id, enabled_sub_services=["mail"]
    )
    flows[flow.flow_id] = flow
    seen: list[dict] = []

    async def _exchange(**kwargs):
        seen.append(kwargs)
        from .conftest import _token_response

        return _token_response()

    monkeypatch.setattr(oauth_client, "exchange_code", _exchange)
    result = await complete_connect(flow_id=flow.flow_id, code="c", iss=iss)
    assert result.connection_id
    assert seen[0]["require_refresh_token"] is True
    assert seen[0]["resource"] is None


async def test_an_issuer_change_mid_login_fails_before_any_token_request(harness, fake: FakeOAuthServer):
    flow_id, _issuer = await _started(harness, fake)
    # The MCP server now lists another server than the login's.
    fake.json("/prm", {"resource": f"{fake.base}/mcp", "authorization_servers": [f"{fake.base}/b"]})
    fake.authorization_server("/b")
    discovery.reset_discovery_cache()
    with pytest.raises(oauth_client.OAuthError):
        await complete_connect(flow_id=flow_id, code="c")
    assert _token_and_revoke_requests(fake) == []
    _no_secret_sent(fake)


async def test_a_flow_started_declared_and_completed_discovered_fails_cleanly(harness, fake: FakeOAuthServer):
    _, _, flows, _, _ = harness
    mcp = _publish(fake)
    flow = _flow("remote", issuer=ACME_ISSUER, resource=None)
    flows[flow.flow_id] = flow
    install_in_place(make_discovered_descriptor(mcp_url=mcp))
    with pytest.raises(oauth_client.OAuthError, match="issuer-mismatch"):
        await complete_connect(flow_id=flow.flow_id, code="c")
    assert _token_and_revoke_requests(fake) == []


async def test_a_completion_whose_resource_changed_fails_before_any_token_request(harness, fake: FakeOAuthServer):
    _, _, flows, _, _ = harness
    mcp = _publish(fake)
    issuer = f"{fake.base}/a"
    flow = _flow("remote", issuer=issuer, resource="https://elsewhere.example.com/mcp")
    flows[flow.flow_id] = flow
    install_in_place(make_discovered_descriptor(mcp_url=mcp))
    with pytest.raises(oauth_client.OAuthError, match="resource"):
        await complete_connect(flow_id=flow.flow_id, code="c", iss=issuer)
    assert _token_and_revoke_requests(fake) == []


async def test_a_token_endpoint_the_guard_refuses_fails_the_exchange(harness, fake: FakeOAuthServer):
    flow_id, issuer = await _started(harness, fake, token_endpoint="https://10.9.9.9/token")
    with pytest.raises(oauth_client.CodeExchangeFailedError, match="refused"):
        await complete_connect(flow_id=flow_id, code="c", iss=issuer)


# -- the orphan revoke ----------------------------------------------------------------


async def test_the_orphan_revoke_goes_to_the_logins_server_with_the_logins_client(
    harness, fake: FakeOAuthServer, monkeypatch
):
    records, _, flows, _, _ = harness
    mcp = _publish(fake, servers=("/b", "/a"))
    server_a = f"{fake.base}/a"
    install_in_place(make_discovered_descriptor(mcp_url=mcp))
    flow = _flow("remote", issuer=server_a, resource=mcp, client_id="doc-1")
    flows[flow.flow_id] = flow
    document_client = authorization.ResolvedClient(
        client_id="doc-1", client_secret=None, auth_method="none", source="document"
    )

    async def _resolve_client(descriptor, resolved, *, redirect_uri=None, client_id=None, stored=None):
        assert client_id == "doc-1"
        return document_client

    monkeypatch.setattr(authorization, "resolve_client", _resolve_client)
    fake.route("POST", "/a/token", Reply(body={"access_token": "orphan-at"}))
    fake.route("POST", "/a/revoke", Reply(status=200))
    records[CID] = _record(grant=None)
    with pytest.raises(ConnectionConflictError):
        await complete_connect(flow_id=flow.flow_id, code="c")
    (revoked,) = fake.requests_to("/a/revoke")
    assert revoked.form == {"token": "orphan-at", "client_id": "doc-1"}
    assert fake.requests_to("/b/revoke") == []


# -- reconnect inheritance -----------------------------------------------------------


async def _reconnect(harness, fake: FakeOAuthServer, record_grant: ConnectionGrant | None, monkeypatch):
    records, _, flows, _, _ = harness
    mcp = _publish(fake)
    issuer = f"{fake.base}/a"
    install_in_place(make_discovered_descriptor(mcp_url=mcp))
    await _vendor_app(client_store.active_client_store(), issuer)
    records[CID] = _record(grant=record_grant)
    flow = _flow(
        "remote",
        issuer=issuer,
        resource=mcp,
        client_id=APP_ID,
        operation=FlowOperation.RECONNECT,
        reconnect_connection_id=CID,
    )
    flows[flow.flow_id] = flow

    async def _no_cooldown(cid):
        return None

    monkeypatch.setattr(making, "clear_refresh_cooldown", _no_cooldown)
    fake.route("POST", "/a/token", Reply(body={"access_token": "new-at"}))
    await complete_connect(flow_id=flow.flow_id, code="c", iss=issuer)
    return records[CID], issuer


async def test_a_reconnect_with_the_same_grant_keeps_the_old_refresh_token(harness, fake: FakeOAuthServer, monkeypatch):
    grant = ConnectionGrant(issuer=f"{fake.base}/a", resource=f"{fake.base}/mcp", client_id=APP_ID)
    record, _ = await _reconnect(harness, fake, grant, monkeypatch)
    assert record.refresh_token is not None
    assert record.refresh_token.get_secret_value() == "old-rt"
    assert record.access_token_expires_at is not None  # the inherited refresh token makes the default life apply
    assert record.scopes_wanted == []


@pytest.mark.parametrize(
    "old_grant",
    [ConnectionGrant(issuer="https://other.example.com"), ConnectionGrant(issuer="SELF", client_id="stored-1"), None],
)
async def test_a_reconnect_under_another_grant_does_not_inherit(harness, fake: FakeOAuthServer, monkeypatch, old_grant):
    if old_grant is not None and old_grant.issuer == "SELF":
        old_grant = ConnectionGrant(issuer=f"{fake.base}/a", client_id="stored-1")
    record, issuer = await _reconnect(harness, fake, old_grant, monkeypatch)
    assert record.refresh_token is None
    assert record.access_token_expires_at is None
    assert record.grant is not None
    assert record.grant.issuer == issuer


async def test_a_reconnect_for_a_further_scope_signs_in_with_a_client_registered_for_it(
    harness, fake: FakeOAuthServer, client_store_fake: FakeClientStore
):
    records, _, flows, _, _ = harness
    issuer = f"{fake.base}/a"
    mcp = _publish(fake, registration_endpoint=f"{fake.base}/register")
    install_in_place(make_discovered_descriptor(mcp_url=mcp))
    client_store_fake.add_row(
        connector_id="remote", issuer=issuer, client_id="narrow", source="dynamic", redirect_uri=REDIRECT
    )
    records[CID] = _record(grant=ConnectionGrant(issuer=issuer, resource=mcp, client_id="narrow"))
    fake.route("POST", "/register", Reply(status=201, body={"client_id": "wide", "client_secret": "s"}))
    result = await start_reconnect(connection_id=CID, way=None, fields={}, return_url="/x", origin=ORIGIN)
    assert isinstance(result, StartConnectResult)
    (registration,) = fake.requests_to("/register", "POST")
    asked = parse_qs(urlparse(result.authorize_url).query)
    assert asked["client_id"] == ["wide"]
    assert set(asked["scope"][0].split()) == {"files.read", "offline_access", "files.write"}
    assert set(registration.json["scope"].split()) == set(asked["scope"][0].split())
    assert flows[result.flow_id].client_id == "wide"


# -- disconnect ----------------------------------------------------------------------


async def test_disconnect_of_a_record_with_no_refresh_token_revokes_the_access_token(harness, monkeypatch):
    records, store, _, _, _ = harness
    records[CID] = _record(grant=None, refresh_token=None, connector_id="acme")
    revoked: list[str] = []

    async def _revoke(*, descriptor, resolved, client, token):
        revoked.append(token)
        return oauth_client.RevokeOutcome(outcome="success", http_status=200)

    monkeypatch.setattr(oauth_client, "revoke", _revoke)
    result = await disconnect(connection_id=CID)
    assert revoked == ["old-at"]
    assert result.vendor_revocation == "revoked"
    assert CID in store.deleted


async def test_disconnect_when_discovery_fails_removes_the_connection(harness, fake: FakeOAuthServer):
    records, store, _, _, _ = harness
    install_in_place(make_discovered_descriptor(mcp_url=f"{fake.base}/mcp"))
    records[CID] = _record(grant=ConnectionGrant(issuer=f"{fake.base}/a", client_id=APP_ID))
    result = await disconnect(connection_id=CID)
    assert result.vendor_revocation == "failed"
    assert CID in store.deleted


async def test_disconnect_when_the_client_is_missing_removes_the_connection(harness, fake: FakeOAuthServer):
    records, store, _, _, _ = harness
    install_in_place(make_discovered_descriptor(mcp_url=_publish(fake)))
    records[CID] = _record(grant=ConnectionGrant(issuer=f"{fake.base}/a", client_id="row-gone"))
    result = await disconnect(connection_id=CID)
    assert result.vendor_revocation == "failed"
    assert _token_and_revoke_requests(fake) == []
    assert CID in store.deleted


async def test_disconnect_when_the_server_no_longer_lists_the_grants_issuer_sends_nothing(
    harness, fake: FakeOAuthServer
):
    records, store, _, _, _ = harness
    install_in_place(make_discovered_descriptor(mcp_url=_publish(fake, servers=("/b",))))
    records[CID] = _record(grant=ConnectionGrant(issuer=f"{fake.base}/a"))
    result = await disconnect(connection_id=CID)
    assert result.vendor_revocation == "failed"
    assert _token_and_revoke_requests(fake) == []
    assert CID in store.deleted


async def test_disconnect_when_the_vendor_app_names_another_server_sends_nothing(
    harness, fake: FakeOAuthServer, client_store_fake: FakeClientStore
):
    records, store, _, _, _ = harness
    install_in_place(make_discovered_descriptor(mcp_url=_publish(fake)))
    await _vendor_app(client_store_fake, f"{fake.base}/b")
    records[CID] = _record(grant=ConnectionGrant(issuer=f"{fake.base}/a", client_id=APP_ID))
    result = await disconnect(connection_id=CID)
    assert result.vendor_revocation == "failed"
    assert _token_and_revoke_requests(fake) == []
    _no_secret_sent(fake)
    assert CID in store.deleted


async def test_disconnect_revokes_at_the_grants_server_with_the_vendor_app(
    harness, fake: FakeOAuthServer, client_store_fake: FakeClientStore
):
    records, store, _, _, _ = harness
    install_in_place(make_discovered_descriptor(mcp_url=_publish(fake)))
    await _vendor_app(client_store_fake, f"{fake.base}/a")
    records[CID] = _record(grant=ConnectionGrant(issuer=f"{fake.base}/a", client_id=APP_ID))
    fake.route("POST", "/a/revoke", Reply(status=200))
    result = await disconnect(connection_id=CID)
    assert result.vendor_revocation == "revoked"
    (revoked,) = fake.requests_to("/a/revoke")
    assert revoked.form == {"token": "old-rt", "client_id": APP_ID, "client_secret": SECRET}
    assert CID in store.deleted


async def test_disconnect_at_a_revocation_endpoint_the_guard_refuses(
    harness, fake: FakeOAuthServer, client_store_fake: FakeClientStore
):
    records, store, _, _, _ = harness
    mcp = _publish(fake, revocation_endpoint="https://172.16.5.5/revoke")
    install_in_place(make_discovered_descriptor(mcp_url=mcp))
    await _vendor_app(client_store_fake, f"{fake.base}/a")
    records[CID] = _record(grant=ConnectionGrant(issuer=f"{fake.base}/a", client_id=APP_ID))
    result = await disconnect(connection_id=CID)
    assert result.vendor_revocation == "failed"
    assert CID in store.deleted


async def test_disconnect_of_a_declared_record_needs_no_client(harness, monkeypatch, client_store_fake):
    # A declared sign-in's revoke sends only the token, so a removed vendor app does not stop it.
    records, _, _, _, _ = harness
    await client_store_fake.delete_manual("acme")
    records[CID] = _record(grant=None, connector_id="acme")
    seen: list = []

    async def _revoke(*, descriptor, resolved, client, token):
        seen.append(client)
        return oauth_client.RevokeOutcome(outcome="success", http_status=200)

    monkeypatch.setattr(oauth_client, "revoke", _revoke)
    result = await disconnect(connection_id=CID)
    assert result.vendor_revocation == "revoked"
    assert seen == [None]
