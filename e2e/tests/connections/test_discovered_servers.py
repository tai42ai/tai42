"""Custom connectors over an MCP server whose sign-in is discovered, on a two-replica stack with access control on.

Each scenario creates a connector over the OAuth MCP fixture's URL (a protected MCP server that is its own
authorization server, :mod:`tai42_e2e_fixtures.oauth_mcp_server`) and drives the public routes with real
keys: discovery, dynamic registration, PKCE, ``resource``, the issuer check, refresh, revocation, the
delete, the maker's own client, the client-identity document, a scope the token lacks, and the mounted
server listed inside a connection's act and bound from its kept listing. Every scenario gets its own fixture
server (a fresh address, so no replica holds its metadata from an earlier scenario); the profile's
``e2e_pair`` item runs over the profile's own fixture server.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any
from urllib.parse import urlparse

import httpx
import pytest
from fastmcp.client.client import CallToolResult

from tai42_e2e.connections import (
    authorize,
    complete,
    connect_oauth,
    connections_of,
    connector_body,
    connector_directory,
    create_connector,
    reconnect_oauth,
    start_connect,
)
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.manifests import DOCUMENT_ORIGIN, PAIR_CONNECTOR
from tai42_e2e.seeding import seed_editor_key
from tai42_e2e.stack import TaiStack
from tai42_e2e.team_things import out_of_reach
from tai42_e2e.tool_calls import BIND_DEADLINE, answer_of, call_as, refusal_text, wait_served
from tai42_e2e.waiting import wait_for_async
from tai42_e2e_fixtures.oauth_mcp_server import DEFAULT_SCOPE, OAuthMcpServer

from ._custom_support import PONG

pytestmark = pytest.mark.needs(
    "kind:connectors",
    "kind:identity",
    "mutable",
    "probe-tools",
    "helper:oauth-mcp-server",
    "topology:replicas",
    "process",
    "setting:CONNECTORS_REDIRECT_URI_ALLOWLIST=stack-origins+https-test-origin",
    "setting:TAI_MCP_MCP_REPROBE_INITIAL_SECONDS=30",
    "setting:TAI_MCP_MCP_REPROBE_MAX_SECONDS=30",
)

_DOCUMENT_HOST = urlparse(DOCUMENT_ORIGIN).netloc
# The editor the profile seeds: a sharee of the connectors a scenario shares.
_EDITOR = "door-editor"


# -- fixtures --------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def stack(discovered_connectors_stack: TaiStack) -> TaiStack:
    return discovered_connectors_stack


@pytest.fixture(scope="module")
def editor_token(stack: TaiStack) -> str:
    return seed_editor_key(stack.infra, stack.resources, owner_id=_EDITOR, key_id="door-editor-key")


@pytest.fixture
def admin_a(stack: TaiStack) -> ApiClient:
    return stack.api(port=stack.port_a)


@pytest.fixture
def admin_b(stack: TaiStack) -> ApiClient:
    return stack.api(port=stack.port_b)


# -- helpers ---------------------------------------------------------------------------------------


def _callback(stack: TaiStack, port: int) -> str:
    return f"{stack.origin(port)}/oauth-bridge.html"


async def _create(api: ApiClient, url: str, name: str, **fields: Any) -> str:
    """Create the connector ``name`` over the MCP server at ``url``, which a person signs in to; answers its id."""
    return str((await create_connector(api, name, url, {"kind": "oauth"}, **fields))["id"])


async def _status(api: ApiClient, method: str, path: str, json_body: Any = None, **kw: Any) -> tuple[int, Any]:
    response = await api.request_raw(method, path, json=json_body, **kw)
    return response.status_code, response.json()


async def _call(
    stack: TaiStack,
    tool: str,
    arguments: dict[str, Any] | None = None,
    *,
    port: int | None = None,
    auth: str | None = None,
) -> CallToolResult:
    return await call_as(stack, auth or stack.auth_token, tool, arguments, port=port)


def _connector_error(result: CallToolResult) -> dict[str, Any]:
    text = refusal_text(result)
    return json.loads(text[text.index("{") :])


def _exchanges(fixture: OAuthMcpServer) -> int:
    return len([r for r in fixture.counters().token_requests if r["grant_type"] == "authorization_code"])


def _authorized_listings(requests: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The ``tools/list`` requests among ``requests`` that carried a bearer."""
    return [
        request
        for request in requests
        if request["method"] == "tools/list"
        and request["headers"].get("authorization", "").lower().startswith("bearer ")
    ]


# -- 1. create and connect with dynamic registration -----------------------------------------------


async def test_a_connect_registers_a_client_and_binds_the_tools(
    stack: TaiStack, server: OAuthMcpServer, admin_a: ApiClient, admin_b: ApiClient, uniq: Callable[[str], str]
) -> None:
    name = uniq("srv")
    looked_up = await admin_a.post("/api/connectors/discover", json={"url": server.mcp_url})
    assert looked_up["sign_in"] == {
        "issuer": server.issuer,
        "resource": server.mcp_url,
        "scopes": [DEFAULT_SCOPE],
        "automatic_client": "dynamic",
    }, looked_up
    assert name not in {view["name"] for view in (await connector_directory(admin_a)).values()}

    connector = await _create(admin_a, server.mcp_url, name)
    view = (await connector_directory(admin_b))[connector]
    (way,) = view["ways"]
    assert (way["id"], way["kind"], way["issuer"], way["automatic_client"]) == (
        "signin",
        "oauth",
        server.issuer,
        "dynamic",
    ), view
    assert server.counters().registrations == []

    connection_id = await connect_oauth(admin_a, admin_b, connector)
    tool = f"{name}__ping"
    await wait_served(stack, tool, token=stack.auth_token)
    status = await admin_a.get("/api/mcp-status")
    assert connector in status["bound"], status
    assert answer_of(await _call(stack, tool)) == PONG

    seen = server.counters()
    assert [r["redirect_uris"] for r in seen.registrations] == [[_callback(stack, stack.port_a)]]
    login = seen.authorizations[-1]
    assert login["resource"] == server.mcp_url
    assert login["code_challenge_method"] == "S256"
    (exchange,) = [r for r in seen.token_requests if r["grant_type"] == "authorization_code"]
    assert exchange["resource"] == server.mcp_url
    # A registered client is the sign-in service's own grant, never client credentials the maker set.
    assert (await connector_directory(admin_a))[connector]["client_credentials"] == "not set"

    # A login started from the other replica's origin registers a client for that callback.
    await admin_a.delete(f"/api/connections/{connection_id}")
    await connect_oauth(admin_b, admin_a, connector)
    assert [r["redirect_uris"] for r in server.counters().registrations] == [
        [_callback(stack, stack.port_a)],
        [_callback(stack, stack.port_b)],
    ]

    # The connection refreshes under its own client.
    second_client = server.counters().registrations[1]["client_id"]
    refreshes = len(server.counters().refreshes)
    server.expire_access_tokens()
    assert answer_of(await _call(stack, tool)) == PONG
    assert {"client_id": second_client, "resource": server.mcp_url, "accepted": True} in (
        server.counters().refreshes[refreshes:]
    )


# -- 2. expiry -------------------------------------------------------------------------------------


async def test_an_expired_token_is_refreshed_once_with_the_resource(
    stack: TaiStack, server: OAuthMcpServer, admin_a: ApiClient, uniq: Callable[[str], str]
) -> None:
    name = uniq("srv")
    connector = await _create(admin_a, server.mcp_url, name)
    await connect_oauth(admin_a, admin_a, connector)
    tool = f"{name}__echo"
    await wait_served(stack, tool, token=stack.auth_token, ports=(stack.port_a,))
    before = len(server.counters().refreshes)
    server.expire_access_tokens()
    assert answer_of(await _call(stack, tool, {"payload": "x"})) == {"echoed": "x"}
    (registration,) = server.counters().registrations
    assert server.counters().refreshes[before:] == [
        {"client_id": registration["client_id"], "resource": server.mcp_url, "accepted": True}
    ]


# -- 3. no refresh token ---------------------------------------------------------------------------


async def test_without_a_refresh_token_an_expired_grant_asks_for_a_reconnect(
    stack: TaiStack, server: OAuthMcpServer, admin_a: ApiClient, uniq: Callable[[str], str]
) -> None:
    server.set(no_refresh_token=True)
    name = uniq("srv")
    connector = await _create(admin_a, server.mcp_url, name)
    connection_id = await connect_oauth(admin_a, admin_a, connector)
    tool = f"{name}__ping"
    await wait_served(stack, tool, token=stack.auth_token, ports=(stack.port_a,))
    assert answer_of(await _call(stack, tool)) == PONG

    server.expire_access_tokens()
    assert _connector_error(await _call(stack, tool))["code"] == "reconnect_required"
    errored = await admin_a.get(f"/api/connections/{connection_id}")
    assert (errored["state"], errored["state_text"]) == (
        "error",
        "the sign-in could not be renewed: the credential has no refresh token",
    ), errored
    await reconnect_oauth(admin_a, admin_a, connection_id)
    assert answer_of(await _call(stack, tool)) == PONG

    await admin_a.delete(f"/api/connections/{connection_id}")
    assert server.counters().revocations[-1] == {"kind": "access"}


# -- 4. no registration: the maker's own client -----------------------------------------------------


async def test_a_server_without_registration_takes_the_makers_client(
    stack: TaiStack,
    server: OAuthMcpServer,
    admin_a: ApiClient,
    admin_b: ApiClient,
    editor_token: str,
    uniq: Callable[[str], str],
) -> None:
    server.set(registration_off=True)
    name = uniq("srv")
    connector = await _create(admin_a, server.mcp_url, name, **{"with": [_EDITOR]})
    view = (await connector_directory(admin_a))[connector]
    assert (view["ways"][0]["automatic_client"], view["client_credentials"]) == ("none", "not set"), view

    status, refused = await _status(
        admin_a, "POST", "/api/connections/start", {"connector_id": connector, "way": "signin"}
    )
    assert (status, refused.get("code")) == (501, "connector-client-credentials-required"), refused

    server.register_by_hand(
        "hand-app",
        secret="hand-secret",
        method="client_secret_post",
        redirect_uris=[_callback(stack, stack.port_a), _callback(stack, stack.port_b)],
    )
    edited = await admin_a.put(
        f"/api/connectors/{connector}",
        json={"credential": {"kind": "oauth", "client": {"client_id": "hand-app", "client_secret": "hand-secret"}}},
    )
    assert (edited["connector"]["client_credentials"], edited["revoked_connections"]) == ("set", 0), edited
    read = await admin_a.get(f"/api/connectors/{connector}")
    client = read["credential"]["client"]
    assert (client["client_id"], client["token_endpoint_auth_method"]) == ("hand-app", "client_secret_post"), read
    assert "hand-secret" not in json.dumps([edited, read])

    editor = admin_a.with_token(editor_token)
    await connect_oauth(editor, admin_b.with_token(editor_token), connector)
    assert server.counters().registrations == []
    assert server.counters().authorizations[-1]["client_id"] == "hand-app"
    tool = f"{name}__ping"
    await wait_served(stack, tool, token=stack.auth_token, ports=(stack.port_a,))
    # The server is one for everyone it is shared with; each call resolves the caller's own connection.
    assert answer_of(await _call(stack, tool, auth=editor_token)) == PONG
    assert f"you have no connection for {view['display_name']}: connect it" in refusal_text(await _call(stack, tool))


# -- 5. an unchallenged initialize -----------------------------------------------------------------


async def test_a_server_that_answers_initialize_without_a_token_is_still_discovered(
    stack: TaiStack, server: OAuthMcpServer, admin_a: ApiClient, uniq: Callable[[str], str]
) -> None:
    server.set(unchallenged_initialize=True)
    name = uniq("srv")
    looked_up = await admin_a.post("/api/connectors/discover", json={"url": server.mcp_url})
    assert (looked_up["sign_in"]["issuer"], looked_up["name_hint"]) == (server.issuer, "e2e-oauth-mcp"), looked_up
    connector = await _create(admin_a, server.mcp_url, name)
    await connect_oauth(admin_a, admin_a, connector)
    tool = f"{name}__ping"
    await wait_served(stack, tool, token=stack.auth_token, ports=(stack.port_a,))
    assert answer_of(await _call(stack, tool)) == PONG


# -- 6. delete -------------------------------------------------------------------------------------


# Two creates, two first connects and two deletes, each re-mounted on both replicas: the test carries its own bound.
@pytest.mark.timeout(300)
async def test_the_delete_ends_the_connection_and_frees_the_name(
    stack: TaiStack, server: OAuthMcpServer, admin_a: ApiClient, admin_b: ApiClient, uniq: Callable[[str], str]
) -> None:
    name = uniq("srv")
    connector = await _create(admin_a, server.mcp_url, name)
    connection_id = await connect_oauth(admin_a, admin_a, connector)

    assert await admin_a.delete(f"/api/connectors/{connector}") == {"revoked_connections": 1}
    for api in (admin_a, admin_b):

        async def gone(api: ApiClient = api) -> bool:
            return connector not in await connector_directory(api)

        await wait_for_async(gone, deadline=BIND_DEADLINE, message=f"{connector} still listed")

    # The delete waits for no sign-in service: its answer is written on the record after it.
    async def let_go() -> bool:
        return (await admin_a.get(f"/api/connections/{connection_id}"))["vendor_revocation"] is not None

    await wait_for_async(let_go, deadline=BIND_DEADLINE, message="the ended grant's revocation was never written")
    ended = await admin_a.get(f"/api/connections/{connection_id}")
    assert (ended["state"], ended["state_text"], ended["vendor_revocation"], ended["unavailable"]) == (
        "revoked",
        f"Server {name} does not exist (deleted)",
        "revoked",
        out_of_reach("connector", connector),
    ), ended
    assert len(server.counters().revocations) == 1
    await admin_a.delete(f"/api/connections/{connection_id}")

    # The delete forgot the connector's client: one created again under the free name registers a new one.
    again = await _create(admin_a, server.mcp_url, name)
    assert again != connector
    await connect_oauth(admin_a, admin_a, again)
    assert len(server.counters().registrations) == 2
    assert await admin_a.delete(f"/api/connectors/{again}") == {"revoked_connections": 1}


# -- 7. a refused client ---------------------------------------------------------------------------


# A create, two first connects and a disconnect, more than the per-test 120 s holds on a loaded host.
@pytest.mark.timeout(240)
async def test_a_client_the_server_forgot_asks_for_a_reconnect_that_registers_again(
    stack: TaiStack, server: OAuthMcpServer, admin_a: ApiClient, editor_token: str, uniq: Callable[[str], str]
) -> None:
    name = uniq("srv")
    connector = await _create(admin_a, server.mcp_url, name, **{"with": [_EDITOR]})
    first = await connect_oauth(admin_a, admin_a, connector)
    editor = admin_a.with_token(editor_token)
    second = await connect_oauth(editor, editor, connector)
    tool = f"{name}__ping"
    await wait_served(stack, tool, token=stack.auth_token, ports=(stack.port_a,))
    (registration,) = server.counters().registrations

    server.forget_client(registration["client_id"])
    server.expire_access_tokens()
    assert _connector_error(await _call(stack, tool))["code"] == "reconnect_required"

    await editor.delete(f"/api/connections/{second}")
    status, _missing = await _status(editor, "GET", f"/api/connections/{second}")
    assert status == 404

    await reconnect_oauth(admin_a, admin_a, first)
    assert len(server.counters().registrations) == 2
    # The server's tools stay served on every replica, and the reconnected connection answers through it.
    for port in (stack.port_a, stack.port_b):
        assert answer_of(await _call(stack, tool, port=port)) == PONG
        async with stack.mcp(port=port, auth=stack.auth_token) as mcp:
            assert tool in await mcp.tool_names(), f"{tool} not served on port {port} after the reconnect"


# -- 8. the URL guard ------------------------------------------------------------------------------


async def test_the_guard_refuses_a_private_address_and_a_private_token_endpoint(
    stack: TaiStack, server: OAuthMcpServer, admin_a: ApiClient, uniq: Callable[[str], str]
) -> None:
    status, refused = await _status(admin_a, "POST", "/api/connectors/discover", {"url": "https://10.255.255.1/mcp"})
    assert status == 400, refused
    assert "TAI_URL_GUARD_ALLOW_CIDRS" in refused["error"]

    server.set(token_endpoint="https://10.255.255.1/token")
    name = uniq("srv")
    connector = await _create(admin_a, server.mcp_url, name)
    started = await start_connect(admin_a, connector, way="signin")
    status, completed = await complete(admin_a, await authorize(started["authorize_url"]))
    assert (status, completed["kind"]) == (400, "failed"), completed
    assert completed["reason"].startswith("token endpoint refused: "), completed
    assert _exchanges(server) == 0
    # The exchange failed at the guard, before any request: the guard's own refusal is in the log of the
    # replica that completed it (a connection failure to the address logs a transport error instead).
    serve_log = stack.process("serve-a").log_path
    refusal = f"token exchange refused by the URL guard ({connector})"

    async def refused_by_the_guard() -> bool:
        return refusal in serve_log.read_text(encoding="utf-8", errors="replace")

    await wait_for_async(refused_by_the_guard, deadline=10.0, message=f"no {refusal!r} in the serve log")


# -- 9. the kept listing ---------------------------------------------------------------------------


# A create, a first connect, a restart of one replica and a server's reload, more than the per-test 120 s holds on a
# loaded host.
@pytest.mark.timeout(360)
async def test_a_server_is_listed_inside_the_first_connect_and_bound_from_its_kept_listing(
    stack: TaiStack, server: OAuthMcpServer, admin_a: ApiClient, admin_b: ApiClient, uniq: Callable[[str], str]
) -> None:
    name = uniq("srv")
    tool = f"{name}__ping"
    # The server is mounted under its connector's id.
    title = await _create(admin_a, server.mcp_url, name)

    # Listed with no credential, the server answers 401: it needs a connection, on every replica.
    needs = (
        f"{title} needs a connection of connector {title}: its tools are listed inside a connect, "
        "a reconnect or a sub-services act of it"
    )
    for api in (admin_a, admin_b):

        async def recorded(api: ApiClient = api) -> bool:
            failed = {row["title"]: row for row in (await api.get("/api/mcp-status")).get("failed") or []}
            row = failed.get(title)
            return row is not None and row["category"] == "auth" and needs in row["message"]

        await wait_for_async(
            recorded, deadline=BIND_DEADLINE, message=f"{title} never recorded as needing a connection"
        )
    assert _authorized_listings(server.counters().mcp_requests) == []

    # The first connect's completion lists the server with the connection and keeps the answer: bound everywhere.
    connection_id = await connect_oauth(admin_a, admin_b, title)
    assert _authorized_listings(server.counters().mcp_requests), server.counters().mcp_requests
    await wait_served(stack, tool, token=stack.auth_token)

    # A replica restarted after it binds the server from the kept listing and asks the server nothing.
    asked = len(server.counters().mcp_requests)
    stack.restart("serve-b")
    await wait_served(stack, tool, token=stack.auth_token, ports=(stack.port_b,))
    assert server.counters().mcp_requests[asked:] == []

    # The reload route asks with no credential; the server's 401 leaves the kept listing bound.
    asked = len(server.counters().mcp_requests)
    await admin_a.request_raw("POST", f"/api/mcp-status/{title}/reload")
    reload_requests = server.counters().mcp_requests[asked:]
    assert reload_requests, "the reload route never asked the server"
    assert all("authorization" not in request["headers"] for request in reload_requests), reload_requests
    for port in (stack.port_a, stack.port_b):
        async with stack.mcp(port=port, auth=stack.auth_token) as mcp:
            assert tool in await mcp.tool_names(), f"{tool} unbound on port {port} after the reload"
    assert answer_of(await _call(stack, tool)) == PONG

    await admin_a.delete(f"/api/connections/{connection_id}")


@pytest.mark.timeout(240)
async def test_the_sub_services_act_lists_the_server_it_enables_as_that_principal(
    stack: TaiStack, oauth_mcp_profile_server: OAuthMcpServer, admin_a: ApiClient, admin_b: ApiClient
) -> None:
    server = oauth_mcp_profile_server
    first, second = f"{PAIR_CONNECTOR}_first__ping", f"{PAIR_CONNECTOR}_second__ping"
    for held in await connections_of(admin_a, PAIR_CONNECTOR):
        await admin_a.delete(f"/api/connections/{held['connection_id']}")

    connection_id = await connect_oauth(admin_a, admin_b, PAIR_CONNECTOR)
    await wait_served(stack, first, token=stack.auth_token)
    await wait_served(stack, second, token=stack.auth_token)
    narrowed = await admin_a.put(
        f"/api/connections/{connection_id}/sub-services", json={"enabled_sub_services": ["first"]}
    )
    assert narrowed["enabled_sub_services"] == ["first"], narrowed

    asked = len(server.counters().mcp_requests)
    widened = await admin_a.put(
        f"/api/connections/{connection_id}/sub-services", json={"enabled_sub_services": ["first", "second"]}
    )
    assert (widened["consent_required"], widened["enabled_sub_services"]) == (False, ["first", "second"]), widened
    # The act listed the servers it enables with the principal's connection, and kept the answer.
    assert _authorized_listings(server.counters().mcp_requests[asked:]), server.counters().mcp_requests[asked:]
    await wait_served(stack, second, token=stack.auth_token)
    assert answer_of(await _call(stack, second)) == PONG
    assert answer_of(await _call(stack, second, port=stack.port_b)) == PONG

    await admin_a.delete(f"/api/connections/{connection_id}")


# -- 10. the issuer check --------------------------------------------------------------------------


# Two creates and three first connects: the test carries its own bound.
@pytest.mark.timeout(360)
async def test_the_redirects_issuer_is_checked_before_any_token_request(
    stack: TaiStack,
    server: OAuthMcpServer,
    second_server: OAuthMcpServer,
    admin_a: ApiClient,
    uniq: Callable[[str], str],
) -> None:
    name = uniq("srv")
    connector = await _create(admin_a, server.mcp_url, name)

    redirect = await authorize((await start_connect(admin_a, connector, way="signin"))["authorize_url"])
    assert redirect["iss"] == server.issuer
    status, completed = await complete(admin_a, redirect)
    assert (status, completed["kind"]) == (200, "success")
    # The connector is a ``one`` connector: the caller's connection ends before its next login starts.
    await admin_a.delete(f"/api/connections/{completed['connection_id']}")

    for control, reason in (
        ({"wrong_iss": True}, "the authorization response's iss is not the issuer this login was started with"),
        (
            {"wrong_iss": False, "omit_iss": True},
            "the authorization response carries no iss although the server sends one",
        ),
    ):
        server.set(**control)
        before = _exchanges(server)
        redirect = await authorize((await start_connect(admin_a, connector, way="signin"))["authorize_url"])
        status, completed = await complete(admin_a, redirect)
        assert (status, completed) == (400, {"kind": "failed", "reason": reason}), control
        assert _exchanges(server) == before

    # A provider error carried with a wrong issuer is refused, and its text is never answered.
    server.set(omit_iss=False, wrong_iss=True)
    redirect = await authorize((await start_connect(admin_a, connector, way="signin"))["authorize_url"])
    status, answer = await _status(
        admin_a,
        "POST",
        "/api/connections/oauth/complete",
        {"state": redirect["state"], "error": "access_denied: SENTINEL-provider-text", "iss": redirect["iss"]},
    )
    assert status == 400
    assert "SENTINEL-provider-text" not in json.dumps(answer)

    # A server that does not advertise the parameter but sends one: equal to the login's issuer
    # completes, another is refused.
    second_server.set(unadvertised_iss=True)
    other = uniq("srv")
    other_connector = await _create(admin_a, second_server.mcp_url, other)
    redirect = await authorize((await start_connect(admin_a, other_connector, way="signin"))["authorize_url"])
    status, completed = await complete(admin_a, redirect)
    assert (status, completed["kind"]) == (200, "success")
    await admin_a.delete(f"/api/connections/{completed['connection_id']}")
    second_server.set(wrong_iss=True)
    before = _exchanges(second_server)
    redirect = await authorize((await start_connect(admin_a, other_connector, way="signin"))["authorize_url"])
    status, completed = await complete(admin_a, redirect)
    assert (status, completed["kind"]) == (400, "failed")
    assert _exchanges(second_server) == before


# -- 11. PKCE support is checked -------------------------------------------------------------------


async def test_a_server_without_pkce_is_refused_before_any_login(
    stack: TaiStack, server: OAuthMcpServer, admin_a: ApiClient, admin_b: ApiClient, uniq: Callable[[str], str]
) -> None:
    connector = await _create(admin_a, server.mcp_url, uniq("srv"))
    server.set(omit_pkce_methods=True)
    status, refused = await _status(admin_a, "POST", "/api/connectors/discover", {"url": server.mcp_url})
    assert (status, refused["step"]) == (400, "pkce-unsupported"), refused
    assert "PKCE" in refused["error"]
    name = uniq("srv")
    body = connector_body(name, server.mcp_url, {"kind": "oauth"})
    status, refused = await _status(admin_a, "POST", "/api/connectors", body)
    assert (status, refused["step"]) == (400, "pkce-unsupported"), refused
    assert name not in {view["name"] for view in (await connector_directory(admin_a)).values()}

    # A connector created while the server supported it cannot start a login on a replica that reads the server now.
    status, refused = await _status(
        admin_b, "POST", "/api/connections/start", {"connector_id": connector, "way": "signin"}
    )
    assert status == 400, refused
    assert "pkce-unsupported" in refused["error"]
    assert server.counters().authorizations == []


# -- 12. the client-identity document --------------------------------------------------------------


# A create and three first connects around two restarts of both replicas: the test carries its own bound.
@pytest.mark.timeout(480)
async def test_a_login_from_an_https_origin_uses_the_client_identity_document(
    stack: TaiStack, server: OAuthMcpServer, admin_a: ApiClient, uniq: Callable[[str], str]
) -> None:
    server.set(client_id_document=True)
    server.serve_documents_of(DOCUMENT_ORIGIN, address=stack.origin(stack.port_a), host=_DOCUMENT_HOST)
    name = uniq("srv")
    connector = await _create(admin_a, server.mcp_url, name)
    document_url = f"{DOCUMENT_ORIGIN}/oauth/client-metadata.json"

    started = await start_connect(admin_a, connector, way="signin", origin=DOCUMENT_ORIGIN)
    redirect = await authorize(started["authorize_url"])
    status, completed = await complete(admin_a, redirect)
    assert (status, completed["kind"]) == (200, "success"), completed
    seen = server.counters()
    assert seen.registrations == []
    assert seen.authorizations[-1]["client_id"] == document_url
    assert seen.document_fetches == [{"client_id": document_url, "accepted": True}]
    (exchange,) = [r for r in seen.token_requests if r["grant_type"] == "authorization_code"]
    assert exchange["client_id"] == document_url
    tool = f"{name}__ping"
    await wait_served(stack, tool, token=stack.auth_token, ports=(stack.port_a,))
    assert answer_of(await _call(stack, tool)) == PONG
    server.expire_access_tokens()
    assert answer_of(await _call(stack, tool)) == PONG
    assert server.counters().refreshes[-1]["accepted"] is True

    # From the stack's plain-http origin the same connector registers a client instead.
    await admin_a.delete(f"/api/connections/{completed['connection_id']}")
    plain = await connect_oauth(admin_a, admin_a, connector)
    assert [r["redirect_uris"] for r in server.counters().registrations] == [[_callback(stack, stack.port_a)]]
    await admin_a.delete(f"/api/connections/{plain}")

    # With the document turned off it is not served and the https login registers a client too.
    stack.restart_with_env({"CONNECTORS_CLIENT_ID_DOCUMENT": "false"})
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.get(f"{stack.origin(stack.port_a)}/oauth/client-metadata.json")
        assert response.status_code == 404
        started = await start_connect(admin_a, connector, way="signin", origin=DOCUMENT_ORIGIN)
        status, completed = await complete(admin_a, await authorize(started["authorize_url"]))
        assert (status, completed["kind"]) == (200, "success"), completed
        assert server.counters().registrations[-1]["redirect_uris"] == [f"{DOCUMENT_ORIGIN}/oauth-bridge.html"]
    finally:
        stack.restart_with_env({"CONNECTORS_CLIENT_ID_DOCUMENT": None})


# -- 13. a scope the token lacks -------------------------------------------------------------------


async def test_a_scope_the_token_lacks_is_answered_and_asked_for_at_the_next_reconnect(
    stack: TaiStack, server: OAuthMcpServer, admin_a: ApiClient, uniq: Callable[[str], str]
) -> None:
    server.set(scope_demands={"echo": "mcp.write"})
    name = uniq("srv")
    connector = await _create(admin_a, server.mcp_url, name)
    connection_id = await connect_oauth(admin_a, admin_a, connector)
    first_scopes = set(server.counters().authorizations[-1].get("scope", "").split())
    echo = f"{name}__echo"
    await wait_served(stack, echo, token=stack.auth_token, ports=(stack.port_a,))

    refreshes = len(server.counters().refreshes)
    refused = _connector_error(await _call(stack, echo, {"payload": "x"}))
    assert (refused["code"], refused["scopes"]) == ("insufficient_scope", ["mcp.write"])
    assert server.counters().tool_calls["echo"] == 1
    assert len(server.counters().refreshes) == refreshes
    view = await admin_a.get(f"/api/connections/{connection_id}")
    assert (view["state"], view["scopes_wanted"]) == ("connected", ["mcp.write"])
    assert answer_of(await _call(stack, f"{name}__ping")) == PONG

    await reconnect_oauth(admin_a, admin_a, connection_id)
    assert set(server.counters().authorizations[-1]["scope"].split()) == first_scopes | {"mcp.write"}
    assert answer_of(await _call(stack, echo, {"payload": "y"})) == {"echoed": "y"}
    view = await admin_a.get(f"/api/connections/{connection_id}")
    assert view["scopes_wanted"] == []
