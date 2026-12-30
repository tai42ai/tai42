"""Custom connectors a person signs in to: the client the sign-in uses and the account it names, on the
discovered-servers profile.

* A client given at the create is every sign-in's, whatever else the service offers; one that does not fit its secret
  or the service is refused, and the vendor-app routes refuse a custom connector.
* The client a sign-in gets with none given: the client-identity document where the deployment serves one, else one
  registered, else none.
* The account's identity and email come of the id token, and a reconnect keeps the identity.
* An edit to a server of another sign-in service signs in there with that service's own client.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest

from tai42_e2e.connections import (
    connect_oauth,
    connector_body,
    create_connector,
    reconnect_oauth,
    start_connect,
    vendor_app_path,
)
from tai42_e2e.httpapi import ApiClient, refusal_of
from tai42_e2e.manifests import DOCUMENT_ORIGIN
from tai42_e2e.stack import TaiStack
from tai42_e2e.started_servers import started
from tai42_e2e.tool_calls import answer_of, call_as, wait_served
from tai42_e2e_fixtures.oauth_mcp_server import OAuthMcpServer

from ._custom_support import (
    PONG,
    IdentityOAuthMcpServer,
    PostOnlyOAuthMcpServer,
)

pytestmark = pytest.mark.needs(
    "kind:connectors",
    "kind:identity",
    "mutable",
    "probe-tools",
    "helper:oauth-mcp-server",
    "topology:replicas",
    "setting:CONNECTORS_REDIRECT_URI_ALLOWLIST=stack-origins+https-test-origin",
)

_SECRET = "custom-client-secret"


@pytest.fixture
def identity_server() -> Iterator[IdentityOAuthMcpServer]:
    yield from started(IdentityOAuthMcpServer())


@pytest.fixture
def post_only_server() -> Iterator[PostOnlyOAuthMcpServer]:
    yield from started(PostOnlyOAuthMcpServer())


@pytest.fixture
def root_b(discovered_connectors_stack: TaiStack) -> ApiClient:
    return discovered_connectors_stack.api(port=discovered_connectors_stack.port_b)


def _oauth(client_id: str, **client: Any) -> dict[str, Any]:
    return {"kind": "oauth", "client": {"client_id": client_id, **client}}


# -- the maker's client ----------------------------------------------------------------------------


@pytest.mark.timeout(300)
async def test_a_client_given_at_the_create_is_every_sign_ins(
    discovered_connectors_stack: TaiStack,
    root: ApiClient,
    root_b: ApiClient,
    server: OAuthMcpServer,
    uniq: Callable[[str], str],
) -> None:
    stack = discovered_connectors_stack
    token = stack.auth_token
    server.set(client_id_document=True)
    server.register_by_hand(
        "given-app",
        secret=_SECRET,
        method="client_secret_basic",
        redirect_uris=[f"{stack.origin(port)}/oauth-bridge.html" for port in stack.app_ports],
    )
    name = uniq("given")
    credential = _oauth("given-app", client_secret=_SECRET, token_endpoint_auth_method="client_secret_basic")
    made = await create_connector(root, name, server.mcp_url, credential)
    assert made["client_credentials"] == "set", made
    read = await root.get(f"/api/connectors/{made['id']}")
    assert read["credential"]["client"] == {
        "client_id": "given-app",
        "token_endpoint_auth_method": "client_secret_basic",
    }
    assert _SECRET not in json.dumps([made, read])

    # The service takes a document and registers clients too; the one given goes first.
    started_there = await start_connect(root, made["id"], way="signin", origin=DOCUMENT_ORIGIN)
    assert parse_qs(urlparse(started_there["authorize_url"]).query)["client_id"] == ["given-app"]
    await connect_oauth(root, root_b, made["id"])
    seen = server.counters()
    assert (seen.registrations, seen.authorizations[-1]["client_id"]) == ([], "given-app")
    await wait_served(stack, f"{name}__ping", token=token)
    assert answer_of(await call_as(stack, token, f"{name}__ping")) == PONG

    route = vendor_app_path(made["id"])
    calls: list[tuple[str, str, dict[str, Any] | None]] = [
        ("GET", route, None),
        ("PUT", route, {"client_id": "another-app"}),
        ("DELETE", route, None),
        ("GET", f"{route}/discovery", None),
    ]
    for method, path, body in calls:
        assert await refusal_of(root, method, path, json=body) == (
            400,
            "the client of a custom connector is its maker's: edit the connector",
        ), (method, path)


@pytest.mark.parametrize(
    ("client", "text"),
    [
        (
            {"token_endpoint_auth_method": "client_secret_post"},
            "client_secret_post needs a client secret",
        ),
        (
            {"client_secret": _SECRET, "token_endpoint_auth_method": "none"},
            "none takes no client secret",
        ),
        (
            {"client_secret": _SECRET, "token_endpoint_auth_method": "client_secret_basic"},
            "the sign-in service does not accept the authentication method 'client_secret_basic'; "
            "it lists: client_secret_post, none",
        ),
    ],
    ids=["no-secret", "a-secret-with-none", "not-listed"],
)
async def test_a_client_that_does_not_fit_is_refused_at_the_create(
    root: ApiClient,
    post_only_server: PostOnlyOAuthMcpServer,
    uniq: Callable[[str], str],
    client: dict[str, str],
    text: str,
) -> None:
    body = connector_body(uniq("refused"), post_only_server.mcp_url, _oauth("app", **client))
    assert await refusal_of(root, "POST", "/api/connectors", json=body) == (400, text)


# -- the client a sign-in gets with none given ------------------------------------------------------


async def _automatic(root: ApiClient, server: OAuthMcpServer, name: str) -> tuple[str, str]:
    """The client a sign-in at ``server`` gets with none given: as the look-up tells it, and a new connector's view."""
    found = await root.post("/api/connectors/discover", json={"url": server.mcp_url})
    made = await create_connector(root, name, server.mcp_url, {"kind": "oauth"})
    return found["sign_in"]["automatic_client"], made["ways"][0]["automatic_client"]


@pytest.mark.needs("process:restart")
@pytest.mark.timeout(480)
async def test_the_automatic_client_is_the_document_then_a_registration_then_none(
    discovered_connectors_stack: TaiStack,
    root: ApiClient,
    server: OAuthMcpServer,
    second_server: OAuthMcpServer,
    uniq: Callable[[str], str],
) -> None:
    stack = discovered_connectors_stack
    server.set(client_id_document=True)
    second_server.set(client_id_document=True, registration_off=True)
    assert await _automatic(root, server, uniq("auto")) == ("document", "document")
    assert await _automatic(root, second_server, uniq("auto")) == ("document", "document")

    stack.restart_with_env({"CONNECTORS_CLIENT_ID_DOCUMENT": "false"})
    try:
        assert await _automatic(root, server, uniq("auto")) == ("dynamic", "dynamic")
        assert await _automatic(root, second_server, uniq("auto")) == ("none", "none")
    finally:
        stack.restart_with_env({"CONNECTORS_CLIENT_ID_DOCUMENT": None})


# -- the account -----------------------------------------------------------------------------------


async def test_the_account_comes_of_the_id_token_and_a_reconnect_keeps_its_identity(
    root: ApiClient, root_b: ApiClient, identity_server: IdentityOAuthMcpServer, uniq: Callable[[str], str]
) -> None:
    made = await create_connector(root, uniq("account"), identity_server.mcp_url, {"kind": "oauth"})
    identity_server.claims = {"sub": "account-1", "email": "alice@example.com"}
    connection = await connect_oauth(root, root_b, made["id"])
    view = await root.get(f"/api/connections/{connection}")
    assert (view["account_identity"], view["details"]) == ("account-1", {"email": "alice@example.com"}), view

    identity_server.claims = {"sub": "account-2", "email": "bob@example.com"}
    assert await reconnect_oauth(root, root_b, connection) == connection
    view = await root.get(f"/api/connections/{connection}")
    assert (view["account_identity"], view["details"]) == ("account-1", {"email": "bob@example.com"}), view


# -- another sign-in service -----------------------------------------------------------------------


@pytest.mark.timeout(300)
async def test_an_edit_to_another_sign_in_service_leaves_the_makers_client_behind(
    discovered_connectors_stack: TaiStack,
    root: ApiClient,
    root_b: ApiClient,
    server: OAuthMcpServer,
    second_server: OAuthMcpServer,
    uniq: Callable[[str], str],
) -> None:
    stack = discovered_connectors_stack
    token = stack.auth_token
    name = uniq("moved")
    made = await create_connector(root, name, server.mcp_url, _oauth("first-app", client_secret=_SECRET))
    assert made["ways"][0]["issuer"] == server.issuer

    edited = await root.put(f"/api/connectors/{made['id']}", json={"definition": {"url": second_server.mcp_url}})
    assert edited["connector"]["ways"][0]["issuer"] == second_server.issuer, edited
    await connect_oauth(root, root_b, made["id"])
    seen = second_server.counters()
    (registered,) = seen.registrations
    assert [login["client_id"] for login in seen.authorizations] == [registered["client_id"]]
    await wait_served(stack, f"{name}__ping", token=token)
    assert answer_of(await call_as(stack, token, f"{name}__ping")) == PONG
    assert server.counters().authorizations == []
