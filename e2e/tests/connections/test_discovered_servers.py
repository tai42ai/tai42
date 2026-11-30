"""MCP servers installed from their address, end to end on a two-replica stack with access control on.

Each scenario installs the OAuth MCP fixture (a protected MCP server that is its own authorization
server, :mod:`tai42_e2e_fixtures.oauth_mcp_server`) from its address through the marketplace — an
``mcp-server`` item whose connector's sign-in is discovered — and drives the public routes with real
keys: discovery, dynamic registration, PKCE, ``resource``, the issuer check, refresh, revocation, the
uninstall, a vendor app set by an administrator, the client-identity document, a scope the token
lacks, the rule that a credential goes only to its connector's own server, and the managed entry
listed inside a connection's act and bound from its kept listing. Every scenario gets its own fixture
server (a fresh address, so no replica holds its metadata from an earlier scenario); the profile's
``e2e_pair`` item runs over the profile's own fixture server.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from typing import Any
from urllib.parse import urlparse

import httpx
import pytest
import yaml
from fastmcp.client.client import CallToolResult
from tai42_contract.connectors.installed import InstalledConnector
from tai42_contract.connectors.providers import (
    ConnectorDescriptor,
    ConnectorWay,
    McpServerDescriptor,
    OAuthSignIn,
    SubServiceDescriptor,
    WayCredential,
)

from tai42_e2e.connections import (
    authorize,
    complete,
    connect_oauth,
    connections_of,
    reconnect_oauth,
    start_connect,
    vendor_app_path,
)
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.manifests import DOCUMENT_ORIGIN, PAIR_CONNECTOR
from tai42_e2e.seeding import seed_editor_key
from tai42_e2e.stack import TaiStack
from tai42_e2e.waiting import wait_for_async
from tai42_e2e_fixtures.oauth_mcp_server import OAuthMcpServer

pytestmark = pytest.mark.needs(
    "kind:connectors",
    "kind:identity",
    "mutable",
    "probe-tools",
    "helper:oauth-mcp-server",
    "topology:replicas",
    "files",
    "process",
    "setting:CONNECTORS_REDIRECT_URI_ALLOWLIST=stack-origins+https-test-origin",
    "setting:TAI_MCP_MCP_REPROBE_INITIAL_SECONDS=30",
    "setting:TAI_MCP_MCP_REPROBE_MAX_SECONDS=30",
)

_DOCUMENT_HOST = urlparse(DOCUMENT_ORIGIN).netloc
# Bounds a bind an act or a write performs: the poll absorbs the act's return and the session round trip.
_BIND_DEADLINE = 90.0
_PONG = {"ok": "pong"}


# -- fixtures --------------------------------------------------------------------------------------


@pytest.fixture
def server() -> Iterator[OAuthMcpServer]:
    fixture = OAuthMcpServer()
    fixture.start()
    try:
        yield fixture
    finally:
        fixture.stop()


@pytest.fixture
def second_server() -> Iterator[OAuthMcpServer]:
    fixture = OAuthMcpServer()
    fixture.start()
    try:
        yield fixture
    finally:
        fixture.stop()


@pytest.fixture(scope="module")
def stack(discovered_connectors_stack: TaiStack) -> TaiStack:
    return discovered_connectors_stack


@pytest.fixture(scope="module")
def editor_token(stack: TaiStack) -> str:
    return seed_editor_key(stack.infra, stack.resources, owner_id="door-editor", key_id="door-editor-key")


@pytest.fixture
def admin_a(stack: TaiStack) -> ApiClient:
    return stack.api(port=stack.port_a)


@pytest.fixture
def admin_b(stack: TaiStack) -> ApiClient:
    return stack.api(port=stack.port_b)


# -- helpers ---------------------------------------------------------------------------------------


def _title(name: str, sub_service: str = "default") -> str:
    """The managed entry of the item ``name`` for ``sub_service``: one for everyone."""
    return f"{name}_{sub_service}"


def _callback(stack: TaiStack, port: int) -> str:
    return f"{stack.origin(port)}/oauth-bridge.html"


async def _install(api: ApiClient, url: str, name: str, **extra: Any) -> dict[str, Any]:
    """Install the server at ``url`` as the item ``name`` (its connector ``name``)."""
    return await api.post("/api/marketplace/install", json={"address": url, "name": name, **extra})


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
    async with stack.mcp(port=port or stack.port_a, auth=auth or stack.auth_token) as mcp:
        return await mcp.call_tool(tool, arguments or {}, raise_on_error=False)


def _ok(result: CallToolResult) -> Any:
    assert not result.is_error, f"the tool call failed: {result.content}"
    return result.data


def _connector_error(result: CallToolResult) -> dict[str, Any]:
    assert result.is_error, f"the tool call succeeded: {result.data}"
    text = "".join(getattr(part, "text", "") for part in result.content)
    return json.loads(text[text.index("{") :])


async def _served(
    stack: TaiStack, tool: str, *, ports: tuple[int, ...] | None = None, deadline: float = _BIND_DEADLINE
) -> None:
    """Wait until ``tool`` is served on every replica in ``ports`` (both by default), each inside ``deadline``."""
    for port in ports or (stack.port_a, stack.port_b):

        async def present(port: int = port) -> bool:
            async with stack.mcp(port=port, auth=stack.auth_token) as mcp:
                return tool in await mcp.tool_names()

        await wait_for_async(present, deadline=deadline, message=f"{tool} never served on port {port}")


async def _directory(api: ApiClient) -> dict[str, dict[str, Any]]:
    listed = await api.get("/api/connections/connectors")
    return {entry["id"]: entry for entry in listed["connectors"]}


def _manifest_document(stack: TaiStack) -> dict[str, Any]:
    return yaml.safe_load((stack.root / "config" / "manifest.yml").read_text()) or {}


async def _replace_manifest(api: ApiClient, document: dict[str, Any]) -> dict[str, Any]:
    return await api.post("/api/manifest/replace", json={"manifest_text": yaml.safe_dump(document)})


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


# -- 1. install and connect with dynamic registration ----------------------------------------------


async def test_install_then_connect_registers_a_client_and_binds_the_tools(
    stack: TaiStack, server: OAuthMcpServer, admin_a: ApiClient, admin_b: ApiClient, uniq: Callable[[str], str]
) -> None:
    name = uniq("srv")
    installed = await _install(admin_a, server.mcp_url, name)
    assert installed["ref"] == name, installed
    discovery = await admin_a.get(f"{vendor_app_path(name, name)}/discovery")
    assert (discovery["authorization_servers"], discovery["client_set"]) == ([server.issuer], True), discovery

    connection_id = await connect_oauth(admin_a, admin_b, name)
    tool = f"{_title(name)}_ping"
    await _served(stack, tool)
    status = await admin_a.get("/api/mcp-status")
    assert _title(name) in status["bound"], status
    assert _ok(await _call(stack, tool)) == _PONG

    seen = server.counters()
    assert [r["redirect_uris"] for r in seen.registrations] == [[_callback(stack, stack.port_a)]]
    login = seen.authorizations[-1]
    assert login["resource"] == server.mcp_url
    assert login["code_challenge_method"] == "S256"
    (exchange,) = [r for r in seen.token_requests if r["grant_type"] == "authorization_code"]
    assert exchange["resource"] == server.mcp_url
    # A registered client is the server's own grant, never a vendor app the administrator set.
    status_code, _none = await _status(admin_a, "GET", vendor_app_path(name, name))
    assert status_code == 404

    # A login started from the other replica's origin registers a client for that callback.
    await admin_a.delete(f"/api/connections/{connection_id}")
    await connect_oauth(admin_b, admin_a, name)
    assert [r["redirect_uris"] for r in server.counters().registrations] == [
        [_callback(stack, stack.port_a)],
        [_callback(stack, stack.port_b)],
    ]

    # The connection refreshes under its own client.
    second_client = server.counters().registrations[1]["client_id"]
    refreshes = len(server.counters().refreshes)
    server.expire_access_tokens()
    assert _ok(await _call(stack, tool)) == _PONG
    assert {"client_id": second_client, "resource": server.mcp_url, "accepted": True} in (
        server.counters().refreshes[refreshes:]
    )


# -- 2. expiry -------------------------------------------------------------------------------------


async def test_an_expired_token_is_refreshed_once_with_the_resource(
    stack: TaiStack, server: OAuthMcpServer, admin_a: ApiClient, uniq: Callable[[str], str]
) -> None:
    name = uniq("srv")
    await _install(admin_a, server.mcp_url, name)
    await connect_oauth(admin_a, admin_a, name)
    tool = f"{_title(name)}_echo"
    await _served(stack, tool, ports=(stack.port_a,))
    before = len(server.counters().refreshes)
    server.expire_access_tokens()
    assert _ok(await _call(stack, tool, {"payload": "x"})) == {"echoed": "x"}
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
    await _install(admin_a, server.mcp_url, name)
    connection_id = await connect_oauth(admin_a, admin_a, name)
    tool = f"{_title(name)}_ping"
    await _served(stack, tool, ports=(stack.port_a,))
    assert _ok(await _call(stack, tool)) == _PONG

    server.expire_access_tokens()
    assert _connector_error(await _call(stack, tool))["code"] == "reconnect_required"
    errored = await admin_a.get(f"/api/connections/{connection_id}")
    assert (errored["state"], errored["state_error"]) == ("error", "the grant has no refresh token"), errored
    await reconnect_oauth(admin_a, admin_a, connection_id)
    assert _ok(await _call(stack, tool)) == _PONG

    await admin_a.delete(f"/api/connections/{connection_id}")
    assert server.counters().revocations[-1] == {"kind": "access"}


# -- 4. no registration; administrators only -------------------------------------------------------


async def test_a_server_without_registration_takes_an_administrators_vendor_app(
    stack: TaiStack,
    server: OAuthMcpServer,
    admin_a: ApiClient,
    admin_b: ApiClient,
    editor_token: str,
    uniq: Callable[[str], str],
) -> None:
    server.set(registration_off=True)
    name = uniq("srv")
    await _install(admin_a, server.mcp_url, name)
    assert (await admin_a.get(f"{vendor_app_path(name, name)}/discovery"))["client_set"] is False

    status, refused = await _status(admin_a, "POST", "/api/connections/start", {"connector_id": name})
    assert (status, refused.get("code")) == (501, "connector-client-credentials-required"), refused

    editor = admin_a.with_token(editor_token)
    for method, path, body in (
        ("POST", "/api/marketplace/discover", {"address": server.mcp_url}),
        ("POST", "/api/marketplace/install", {"address": server.mcp_url, "name": uniq("srv")}),
        ("POST", "/api/marketplace/uninstall", {"ref": name}),
        ("PUT", vendor_app_path(name, name), {"client_id": "x", "issuer": server.issuer}),
    ):
        response = await editor.request_raw(method, path, json=body)
        assert response.status_code == 403, f"{method} {path}: {response.status_code} {response.text}"

    status, refused = await _status(admin_a, "PUT", vendor_app_path(name, name), {"client_id": "hand-app"})
    assert (status, refused["code"], refused["issuers"]) == (400, "connector-client-issuer-required", [server.issuer])

    server.register_by_hand(
        "hand-app",
        secret="hand-secret",
        method="client_secret_post",
        redirect_uris=[_callback(stack, stack.port_a), _callback(stack, stack.port_b)],
    )
    vendor_app = await admin_a.put(
        vendor_app_path(name, name),
        json={"client_id": "hand-app", "client_secret": "hand-secret", "issuer": server.issuer},
    )
    assert (vendor_app["client_id"], vendor_app["issuer"], vendor_app["secret_set"]) == (
        "hand-app",
        server.issuer,
        True,
    ), vendor_app
    assert "client_secret" not in vendor_app, vendor_app

    await connect_oauth(editor, admin_b.with_token(editor_token), name)
    assert server.counters().registrations == []
    assert server.counters().authorizations[-1]["client_id"] == "hand-app"
    tool = f"{_title(name)}_ping"
    await _served(stack, tool, ports=(stack.port_a,))
    # The entry is one for everyone; each call resolves the caller's own connection.
    assert _ok(await _call(stack, tool, auth=editor_token)) == _PONG
    assert _connector_error(await _call(stack, tool))["code"] == "connection_refused"


# -- 5. an unchallenged initialize -----------------------------------------------------------------


async def test_a_server_that_answers_initialize_without_a_token_is_still_discovered(
    stack: TaiStack, server: OAuthMcpServer, admin_a: ApiClient, uniq: Callable[[str], str]
) -> None:
    server.set(unchallenged_initialize=True)
    name = uniq("srv")
    looked_up = await admin_a.post("/api/marketplace/discover", json={"address": server.mcp_url})
    assert looked_up["issuer"] == server.issuer
    await _install(admin_a, server.mcp_url, name)
    await connect_oauth(admin_a, admin_a, name)
    tool = f"{_title(name)}_ping"
    await _served(stack, tool, ports=(stack.port_a,))
    assert _ok(await _call(stack, tool)) == _PONG


# -- 6. uninstall ----------------------------------------------------------------------------------


# Every install and uninstall reloads both replicas in turn; this test makes two installs, two first connects, a
# disconnect and two uninstalls, more than the package's per-test 120 s holds on a loaded host, so the test carries
# its own bound.
@pytest.mark.timeout(300)
async def test_the_uninstall_waits_for_a_disconnect_then_frees_the_name(
    stack: TaiStack, server: OAuthMcpServer, admin_a: ApiClient, admin_b: ApiClient, uniq: Callable[[str], str]
) -> None:
    name = uniq("srv")
    await _install(admin_a, server.mcp_url, name)
    connection_id = await connect_oauth(admin_a, admin_a, name)

    status, refused = await _status(admin_a, "POST", "/api/marketplace/uninstall", {"ref": name})
    assert status == 409, refused
    assert refused["error"] == f"connector {name} has 1 connection(s) in use; disconnect them first", refused

    revocations = len(server.counters().revocations)
    await admin_a.delete(f"/api/connections/{connection_id}")
    assert len(server.counters().revocations) == revocations + 1
    await admin_a.post("/api/marketplace/uninstall", json={"ref": name})
    for api in (admin_a, admin_b):

        async def gone(api: ApiClient = api) -> bool:
            return name not in await _directory(api)

        await wait_for_async(gone, deadline=_BIND_DEADLINE, message=f"{name} still listed")

    # The uninstall forgot the item's client: the name is free, and the item installed again registers a new one.
    await _install(admin_a, server.mcp_url, name)
    again = await connect_oauth(admin_a, admin_a, name)
    assert len(server.counters().registrations) == 2
    await admin_a.delete(f"/api/connections/{again}")
    await admin_a.post("/api/marketplace/uninstall", json={"ref": name})


# -- 7. a refused client ---------------------------------------------------------------------------


# Every install reloads both replicas in turn; this test makes an install, two first connects and a disconnect, more
# than the package's per-test 120 s holds on a loaded host, so the test carries its own bound.
@pytest.mark.timeout(240)
async def test_a_client_the_server_forgot_asks_for_a_reconnect_that_registers_again(
    stack: TaiStack, server: OAuthMcpServer, admin_a: ApiClient, editor_token: str, uniq: Callable[[str], str]
) -> None:
    name = uniq("srv")
    await _install(admin_a, server.mcp_url, name)
    first = await connect_oauth(admin_a, admin_a, name)
    editor = admin_a.with_token(editor_token)
    second = await connect_oauth(editor, editor, name)
    tool = f"{_title(name)}_ping"
    await _served(stack, tool, ports=(stack.port_a,))
    (registration,) = server.counters().registrations

    server.forget_client(registration["client_id"])
    server.expire_access_tokens()
    assert _connector_error(await _call(stack, tool))["code"] == "reconnect_required"

    await editor.delete(f"/api/connections/{second}")
    status, _missing = await _status(editor, "GET", f"/api/connections/{second}")
    assert status == 404

    await reconnect_oauth(admin_a, admin_a, first)
    assert len(server.counters().registrations) == 2
    # The entry stays served on every replica, and the reconnected connection answers through it.
    for port in (stack.port_a, stack.port_b):
        assert _ok(await _call(stack, tool, port=port)) == _PONG
        async with stack.mcp(port=port, auth=stack.auth_token) as mcp:
            assert tool in await mcp.tool_names(), f"{tool} not served on port {port} after the reconnect"

    status, _refused = await _status(admin_a, "POST", "/api/marketplace/uninstall", {"ref": name})
    assert status == 409
    await admin_a.delete(f"/api/connections/{first}")
    await admin_a.post("/api/marketplace/uninstall", json={"ref": name})


# -- 8. the URL guard ------------------------------------------------------------------------------


async def test_the_guard_refuses_a_private_address_and_a_private_token_endpoint(
    stack: TaiStack, server: OAuthMcpServer, admin_a: ApiClient, uniq: Callable[[str], str]
) -> None:
    status, refused = await _status(
        admin_a, "POST", "/api/marketplace/discover", {"address": "https://10.255.255.1/mcp"}
    )
    assert status == 400, refused
    assert "TAI_URL_GUARD_ALLOW_CIDRS" in refused["error"]

    server.set(token_endpoint="https://10.255.255.1/token")
    name = uniq("srv")
    await _install(admin_a, server.mcp_url, name)
    started = await start_connect(admin_a, name)
    status, completed = await complete(admin_a, await authorize(started["authorize_url"]))
    assert (status, completed["kind"], completed["reason"]) == (400, "failed", "CodeExchangeFailedError"), completed
    assert _exchanges(server) == 0
    # The exchange failed at the guard, before any request: the guard's own refusal is in the log of the
    # replica that completed it (a connection failure to the address logs a transport error instead).
    serve_log = stack.process("serve-a").log_path
    refusal = f"token exchange refused by the URL guard ({name})"

    async def refused_by_the_guard() -> bool:
        return refusal in serve_log.read_text(encoding="utf-8", errors="replace")

    await wait_for_async(refused_by_the_guard, deadline=10.0, message=f"no {refusal!r} in the serve log")


# -- 9. the kept listing ---------------------------------------------------------------------------


# An install, a first connect, a restart of one replica and a fleet reload, more than the package's per-test 120 s
# holds on a loaded host, so the test carries its own bound.
@pytest.mark.timeout(360)
async def test_the_entry_is_listed_inside_the_first_connect_and_bound_from_its_kept_listing(
    stack: TaiStack, server: OAuthMcpServer, admin_a: ApiClient, admin_b: ApiClient, uniq: Callable[[str], str]
) -> None:
    name = uniq("srv")
    title = _title(name)
    tool = f"{title}_ping"
    await _install(admin_a, server.mcp_url, name)

    # Listed with no credential, the server answers 401: the entry needs a connection, on every replica.
    needs = (
        f"{title} needs a connection of connector {name}: its tools are listed inside a connect, "
        "a reconnect or a sub-services act of it"
    )
    for api in (admin_a, admin_b):

        async def recorded(api: ApiClient = api) -> bool:
            failed = {row["title"]: row for row in (await api.get("/api/mcp-status")).get("failed") or []}
            row = failed.get(title)
            return row is not None and row["category"] == "auth" and needs in row["message"]

        await wait_for_async(
            recorded, deadline=_BIND_DEADLINE, message=f"{title} never recorded as needing a connection"
        )
    assert _authorized_listings(server.counters().mcp_requests) == []

    # The first connect's completion lists the entry with the connection and keeps the answer: bound everywhere.
    connection_id = await connect_oauth(admin_a, admin_b, name)
    assert _authorized_listings(server.counters().mcp_requests), server.counters().mcp_requests
    await _served(stack, tool)

    # A replica restarted after it binds the entry from the kept listing and asks the server nothing.
    asked = len(server.counters().mcp_requests)
    stack.restart("serve-b")
    await _served(stack, tool, ports=(stack.port_b,))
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
    assert _ok(await _call(stack, tool)) == _PONG

    await admin_a.delete(f"/api/connections/{connection_id}")


@pytest.mark.timeout(240)
async def test_the_sub_services_act_lists_the_entry_it_enables_as_that_principal(
    stack: TaiStack, oauth_mcp_profile_server: OAuthMcpServer, admin_a: ApiClient, admin_b: ApiClient
) -> None:
    server = oauth_mcp_profile_server
    first, second = f"{_title(PAIR_CONNECTOR, 'first')}_ping", f"{_title(PAIR_CONNECTOR, 'second')}_ping"
    for held in await connections_of(admin_a, PAIR_CONNECTOR):
        await admin_a.delete(f"/api/connections/{held['connection_id']}")

    connection_id = await connect_oauth(admin_a, admin_b, PAIR_CONNECTOR)
    await _served(stack, first)
    await _served(stack, second)
    narrowed = await admin_a.put(
        f"/api/connections/{connection_id}/sub-services", json={"enabled_sub_services": ["first"]}
    )
    assert narrowed["enabled_sub_services"] == ["first"], narrowed

    asked = len(server.counters().mcp_requests)
    widened = await admin_a.put(
        f"/api/connections/{connection_id}/sub-services", json={"enabled_sub_services": ["first", "second"]}
    )
    assert (widened["consent_required"], widened["enabled_sub_services"]) == (False, ["first", "second"]), widened
    # The act listed the entries it enables with the principal's connection, and kept the answer.
    assert _authorized_listings(server.counters().mcp_requests[asked:]), server.counters().mcp_requests[asked:]
    await _served(stack, second)
    assert _ok(await _call(stack, second)) == _PONG
    assert _ok(await _call(stack, second, port=stack.port_b)) == _PONG

    await admin_a.delete(f"/api/connections/{connection_id}")


# -- 10. a credential goes only to its connector's server ------------------------------------------


# An install, a first connect and an entry write, each a fleet reload: the test carries its own bound.
@pytest.mark.timeout(240)
async def test_a_connections_credential_goes_only_to_its_connectors_server(
    stack: TaiStack,
    server: OAuthMcpServer,
    second_server: OAuthMcpServer,
    admin_a: ApiClient,
    editor_token: str,
    uniq: Callable[[str], str],
) -> None:
    name = uniq("srv")
    await _install(admin_a, server.mcp_url, name)
    await connect_oauth(admin_a, admin_a, name)
    own_tool = f"{_title(name)}_ping"
    await _served(stack, own_tool, ports=(stack.port_a,))

    second_server.set(anonymous_listing=True)
    forged = uniq("forged")
    editor = admin_a.with_token(editor_token)
    await editor.post(
        "/api/mcp-config/entries",
        json={
            "entries": [
                {
                    "title": forged,
                    "config": {"type": "http", "url": second_server.mcp_url},
                    "managed": {"connector_id": name, "sub_service": "default"},
                }
            ]
        },
    )
    await _served(stack, f"{forged}_ping", ports=(stack.port_a,))
    refused = _connector_error(await _call(stack, f"{forged}_ping"))
    assert forged in refused["message"], refused
    assert all("authorization" not in request["headers"] for request in second_server.counters().mcp_requests)
    assert second_server.counters().tool_calls == {}
    assert _ok(await _call(stack, own_tool)) == _PONG


# -- 11. the issuer check --------------------------------------------------------------------------


# Two installs and three first connects, each a fleet reload: the test carries its own bound.
@pytest.mark.timeout(360)
async def test_the_redirects_issuer_is_checked_before_any_token_request(
    stack: TaiStack,
    server: OAuthMcpServer,
    second_server: OAuthMcpServer,
    admin_a: ApiClient,
    uniq: Callable[[str], str],
) -> None:
    name = uniq("srv")
    await _install(admin_a, server.mcp_url, name)

    redirect = await authorize((await start_connect(admin_a, name))["authorize_url"])
    assert redirect["iss"] == server.issuer
    status, completed = await complete(admin_a, redirect)
    assert (status, completed["kind"]) == (200, "success")
    # The connector is a ``one`` connector: the caller's connection ends before its next login starts.
    await admin_a.delete(f"/api/connections/{completed['connection_id']}")

    for control in ({"wrong_iss": True}, {"wrong_iss": False, "omit_iss": True}):
        server.set(**control)
        before = _exchanges(server)
        redirect = await authorize((await start_connect(admin_a, name))["authorize_url"])
        status, completed = await complete(admin_a, redirect)
        assert (status, completed) == (400, {"kind": "failed", "reason": "IssuerMismatch"}), control
        assert _exchanges(server) == before

    # A provider error carried with a wrong issuer is refused, and its text is never answered.
    server.set(omit_iss=False, wrong_iss=True)
    redirect = await authorize((await start_connect(admin_a, name))["authorize_url"])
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
    await _install(admin_a, second_server.mcp_url, other)
    redirect = await authorize((await start_connect(admin_a, other))["authorize_url"])
    status, completed = await complete(admin_a, redirect)
    assert (status, completed["kind"]) == (200, "success")
    await admin_a.delete(f"/api/connections/{completed['connection_id']}")
    second_server.set(wrong_iss=True)
    before = _exchanges(second_server)
    redirect = await authorize((await start_connect(admin_a, other))["authorize_url"])
    status, completed = await complete(admin_a, redirect)
    assert (status, completed["kind"]) == (400, "failed")
    assert _exchanges(second_server) == before


# -- 12. PKCE support is checked -------------------------------------------------------------------


async def test_a_server_without_pkce_is_refused_before_any_login(
    stack: TaiStack, server: OAuthMcpServer, admin_a: ApiClient, admin_b: ApiClient, uniq: Callable[[str], str]
) -> None:
    server.set(omit_pkce_methods=True)
    status, refused = await _status(admin_a, "POST", "/api/marketplace/discover", {"address": server.mcp_url})
    assert status == 400
    assert refused["step"] == "pkce-unsupported"
    assert "PKCE" in refused["error"]
    status, refused = await _status(
        admin_a, "POST", "/api/marketplace/install", {"address": server.mcp_url, "name": uniq("srv")}
    )
    assert (status, refused["step"]) == (400, "pkce-unsupported"), refused

    # Written by an administrator through the manifest, the connector cannot start a login either.
    name = uniq("srv")
    written = InstalledConnector(
        item=name,
        cardinality="one",
        display_name="No PKCE",
        connector=ConnectorDescriptor(
            id=name,
            ways=[
                ConnectorWay(id="signin", label="Sign in", credential=WayCredential(kind="oauth", oauth=OAuthSignIn()))
            ],
            sub_services={
                "default": SubServiceDescriptor(
                    id="default",
                    display_name="Default",
                    mcp_server=McpServerDescriptor(type="http", url=server.mcp_url),
                )
            },
        ),
    )
    document = _manifest_document(stack)
    document["connectors"] = [*(document.get("connectors") or []), written.model_dump(mode="json", exclude_none=True)]
    await _replace_manifest(admin_a, document)
    status, refused = await _status(admin_b, "POST", "/api/connections/start", {"connector_id": name})
    assert status == 400, refused
    assert "pkce-unsupported" in refused["error"]
    assert server.counters().authorizations == []


# -- 13. the client-identity document --------------------------------------------------------------


# An install and three first connects around two restarts of both replicas: the test carries its own bound.
@pytest.mark.timeout(480)
async def test_a_login_from_an_https_origin_uses_the_client_identity_document(
    stack: TaiStack, server: OAuthMcpServer, admin_a: ApiClient, uniq: Callable[[str], str]
) -> None:
    server.set(client_id_document=True)
    server.serve_documents_of(DOCUMENT_ORIGIN, address=stack.origin(stack.port_a), host=_DOCUMENT_HOST)
    name = uniq("srv")
    await _install(admin_a, server.mcp_url, name)
    document_url = f"{DOCUMENT_ORIGIN}/oauth/client-metadata.json"

    started = await start_connect(admin_a, name, origin=DOCUMENT_ORIGIN)
    redirect = await authorize(started["authorize_url"])
    status, completed = await complete(admin_a, redirect)
    assert (status, completed["kind"]) == (200, "success"), completed
    seen = server.counters()
    assert seen.registrations == []
    assert seen.authorizations[-1]["client_id"] == document_url
    assert seen.document_fetches == [{"client_id": document_url, "accepted": True}]
    (exchange,) = [r for r in seen.token_requests if r["grant_type"] == "authorization_code"]
    assert exchange["client_id"] == document_url
    tool = f"{_title(name)}_ping"
    await _served(stack, tool, ports=(stack.port_a,))
    assert _ok(await _call(stack, tool)) == _PONG
    server.expire_access_tokens()
    assert _ok(await _call(stack, tool)) == _PONG
    assert server.counters().refreshes[-1]["accepted"] is True

    # From the stack's plain-http origin the same connector registers a client instead.
    await admin_a.delete(f"/api/connections/{completed['connection_id']}")
    plain = await connect_oauth(admin_a, admin_a, name)
    assert [r["redirect_uris"] for r in server.counters().registrations] == [[_callback(stack, stack.port_a)]]
    await admin_a.delete(f"/api/connections/{plain}")

    # With the document turned off it is not served and the https login registers a client too.
    stack.restart_with_env({"CONNECTORS_CLIENT_ID_DOCUMENT": "false"})
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.get(f"{stack.origin(stack.port_a)}/oauth/client-metadata.json")
        assert response.status_code == 404
        started = await start_connect(admin_a, name, origin=DOCUMENT_ORIGIN)
        status, completed = await complete(admin_a, await authorize(started["authorize_url"]))
        assert (status, completed["kind"]) == (200, "success"), completed
        assert server.counters().registrations[-1]["redirect_uris"] == [f"{DOCUMENT_ORIGIN}/oauth-bridge.html"]
    finally:
        stack.restart_with_env({"CONNECTORS_CLIENT_ID_DOCUMENT": None})


# -- 14. a scope the token lacks -------------------------------------------------------------------


async def test_a_scope_the_token_lacks_is_answered_and_asked_for_at_the_next_reconnect(
    stack: TaiStack, server: OAuthMcpServer, admin_a: ApiClient, uniq: Callable[[str], str]
) -> None:
    server.set(scope_demands={"echo": "mcp.write"})
    name = uniq("srv")
    await _install(admin_a, server.mcp_url, name)
    connection_id = await connect_oauth(admin_a, admin_a, name)
    first_scopes = set(server.counters().authorizations[-1].get("scope", "").split())
    echo = f"{_title(name)}_echo"
    await _served(stack, echo, ports=(stack.port_a,))

    refreshes = len(server.counters().refreshes)
    refused = _connector_error(await _call(stack, echo, {"payload": "x"}))
    assert (refused["code"], refused["scopes"]) == ("insufficient_scope", ["mcp.write"])
    assert server.counters().tool_calls["echo"] == 1
    assert len(server.counters().refreshes) == refreshes
    view = await admin_a.get(f"/api/connections/{connection_id}")
    assert (view["state"], view["scopes_wanted"]) == ("connected", ["mcp.write"])
    assert _ok(await _call(stack, f"{_title(name)}_ping")) == _PONG

    await reconnect_oauth(admin_a, admin_a, connection_id)
    assert set(server.counters().authorizations[-1]["scope"].split()) == first_scopes | {"mcp.write"}
    assert _ok(await _call(stack, echo, {"payload": "y"})) == {"echoed": "y"}
    view = await admin_a.get(f"/api/connections/{connection_id}")
    assert view["scopes_wanted"] == []
