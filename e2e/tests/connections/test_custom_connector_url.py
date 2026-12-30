"""Custom connectors over a server's URL, connected with a key or with nothing, on the discovered-servers profile.

* A key a person enters and the headers the maker sets reach the connector's own server and no other, wherever that
  server redirects the request.
* A connector of no credential connects with nothing; its rename and its tools not offered end no connection.
* A declaration the type does not take is refused, naming the field.
* Every act on a connection first reads its connector in the reach of the principal acting.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import Any

import pytest

from tai42_e2e.connections import connections_of, connector_body, connector_directory, create_connector, start_connect
from tai42_e2e.httpapi import ApiClient, refusal_of
from tai42_e2e.stack import TaiStack
from tai42_e2e.started_servers import started
from tai42_e2e.team_things import out_of_reach
from tai42_e2e.tool_calls import answer_of, call_as, refusal_text, wait_served

from ._custom_support import (
    KEY_CREDENTIAL,
    KEY_FIELD,
    KEY_WAY,
    PONG,
    HeaderMcpServer,
    administrator,
)

pytestmark = pytest.mark.needs(
    "kind:connectors", "kind:identity", "kind:accounts", "mutable", "probe-tools", "topology:replicas"
)


@pytest.fixture
def own() -> Iterator[HeaderMcpServer]:
    yield from started(HeaderMcpServer())


@pytest.fixture
def other() -> Iterator[HeaderMcpServer]:
    yield from started(HeaderMcpServer())


# -- the credential and the headers ----------------------------------------------------------------


@pytest.mark.timeout(300)
async def test_a_key_goes_to_the_connectors_own_server_alone(
    discovered_connectors_stack: TaiStack,
    root: ApiClient,
    own: HeaderMcpServer,
    other: HeaderMcpServer,
    uniq: Callable[[str], str],
) -> None:
    stack = discovered_connectors_stack
    token = stack.auth_token
    name, beside = uniq("own"), uniq("other")
    # The connector's own key header is sent in place of the one everyone's headers hold.
    headers = {"X-Org": "acme", "x-api-key": "everyone"}
    made = await create_connector(root, name, own.url, KEY_CREDENTIAL, definition={"url": own.url, "headers": headers})
    (way,) = made["ways"]
    assert (way["id"], way["kind"], way["issuer"], way["automatic_client"]) == (KEY_WAY, "form", None, None), made
    assert way["fields"] == [
        {
            "key": KEY_FIELD,
            "name": "X-Api-Key",
            "label": "API key",
            "secret": True,
            "required": True,
            "prefix": "Key ",
        }
    ]
    source = made["source"]
    assert (source["kind"], source["type"], source["visibility"], source["mine"]) == (
        "custom",
        "mcp-url",
        "private",
        True,
    ), source
    assert made["client_credentials"] is None
    second = await create_connector(root, beside, other.url, KEY_CREDENTIAL)

    start = "/api/connections/start"
    for fields, text in (
        ({}, f"{KEY_FIELD} is required"),
        ({KEY_FIELD: "k", "x_org": "k"}, f"x_org is not a field of way {KEY_WAY}"),
    ):
        body = {"connector_id": made["id"], "way": KEY_WAY, "fields": fields}
        status, error = await refusal_of(root, "POST", start, json=body)
        assert (status, text in error) == (400, True), error

    await start_connect(root, made["id"], way=KEY_WAY, fields={KEY_FIELD: "own-key"})
    await start_connect(root, second["id"], way=KEY_WAY, fields={KEY_FIELD: "other-key"})
    await wait_served(stack, f"{name}__ping", token=token)
    await wait_served(stack, f"{beside}__ping", token=token)
    assert answer_of(await call_as(stack, token, f"{name}__ping")) == PONG
    assert answer_of(await call_as(stack, token, f"{beside}__ping")) == PONG
    assert {request["x-org"] for request in own.requests} == {"acme"}
    assert own.requests[-1]["x-api-key"] == "Key own-key"
    assert other.requests[-1]["x-api-key"] == "Key other-key"
    assert not any("own-key" in str(request) or "x-org" in request for request in other.requests)
    assert not any("other-key" in str(request) for request in own.requests)

    seen = len(own.requests)
    own.redirect_to = other.url
    refusal_text(await call_as(stack, token, f"{name}__ping"))
    assert len(own.requests) > seen
    assert not any("own-key" in str(request) or "x-org" in request for request in other.requests)


# -- no credential ---------------------------------------------------------------------------------


@pytest.mark.timeout(300)
async def test_a_connector_of_no_credential_connects_with_nothing_and_keeps_its_connection_through_a_rename(
    discovered_connectors_stack: TaiStack, root: ApiClient, own: HeaderMcpServer, uniq: Callable[[str], str]
) -> None:
    stack = discovered_connectors_stack
    token = stack.auth_token
    name, renamed = uniq("open"), uniq("again")
    made = await create_connector(root, name, own.url)
    assert [(way["id"], way["kind"], way["fields"]) for way in made["ways"]] == [("connect", "none", [])], made

    body = {"connector_id": made["id"], "way": "connect", "fields": {"key": "k"}}
    assert await refusal_of(root, "POST", "/api/connections/start", json=body) == (400, "way connect takes no fields")
    connection = await start_connect(root, made["id"], way="connect")
    body = {"connector_id": made["id"], "way": "connect"}
    assert await refusal_of(root, "POST", "/api/connections/start", json=body) == (
        409,
        f"you already have a connection for Server {name}: reconnect it",
    )
    await wait_served(stack, f"{name}__echo", token=token)
    assert answer_of(await call_as(stack, token, f"{name}__echo", {"payload": "x"})) == {"echoed": "x"}

    path = f"/api/connectors/{made['id']}"
    edit = {"name": renamed, "display_name": "Renamed", "exclude_tools": ["echo"]}
    edited = await root.put(path, json=edit)
    assert (edited["revoked_connections"], edited["connector"]["id"]) == (0, made["id"]), edited
    assert edited["connector"]["exclude_tools"] == ["echo"]
    await wait_served(stack, f"{renamed}__ping", token=token)
    assert answer_of(await call_as(stack, token, f"{renamed}__ping")) == PONG
    async with stack.mcp(port=stack.port_a, auth=token) as mcp:
        served = set(await mcp.tool_names())
    assert not served & {f"{name}__ping", f"{name}__echo", f"{renamed}__echo"}
    tools = {tool["name"]: tool["offered"] for tool in (await root.get(path))["tools"]}
    assert tools == {"ping": True, "echo": False}
    (kept,) = await connections_of(root, made["id"])
    assert (kept["connection_id"], kept["state"]) == (connection["connection_id"], "connected"), kept


# -- the refused declarations ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("changed", "text"),
    [
        ({"name": "Bad-Name"}, "connector name Bad-Name must match ^[a-z][a-z0-9_]{0,31}$"),
        ({"type": "mcp-none"}, "type mcp-none is not a registered type: "),
        ({"category": "nowhere"}, "category nowhere is not one of: "),
        ({"definition": {}}, "url is required"),
        ({"definition": {"url": "http://mcp.example.com/mcp"}}, "url must be an https URL (http for a loopback host)"),
        ({"definition": {"url": "https://mcp.example.com", "command": "x"}}, "command is not a field of type mcp-url"),
        ({"sandbox_profile": "small"}, "sandbox_profile is not a field of type mcp-url"),
        (
            {"credential": {"kind": "form", "fields": [{"name": "X Key", "label": "Key"}]}},
            "field name X Key must match ",
        ),
        (
            {"credential": {"kind": "none", "client": {"client_id": "app"}}},
            "client is given with an oauth credential alone",
        ),
    ],
    ids=["name", "type", "category", "no-url", "plain-http", "field", "profile", "header-name", "client"],
)
async def test_a_declaration_the_type_does_not_take_is_refused_naming_it(
    root: ApiClient, uniq: Callable[[str], str], changed: dict[str, Any], text: str
) -> None:
    name = uniq("refused")
    body = {**connector_body(name, "https://mcp.example.com/mcp"), **changed}
    status, error = await refusal_of(root, "POST", "/api/connectors", json=body)
    assert (status, text in error) == (400, True), error
    assert not {name, "Bad-Name"} & {view["name"] for view in (await connector_directory(root)).values()}


async def test_a_sign_in_is_refused_over_a_server_that_publishes_none(
    root: ApiClient, own: HeaderMcpServer, uniq: Callable[[str], str]
) -> None:
    body = connector_body(uniq("refused"), own.url, {"kind": "oauth"})
    assert await refusal_of(root, "POST", "/api/connectors", json=body) == (
        400,
        f"{own.url} publishes no sign-in: connect it with fields or with no credential",
    )


# -- the connector is read first -------------------------------------------------------------------


@pytest.mark.timeout(300)
async def test_every_act_on_a_connection_first_reads_its_connector_in_the_actors_reach(
    discovered_connectors_stack: TaiStack, root: ApiClient, own: HeaderMcpServer, uniq: Callable[[str], str]
) -> None:
    stack = discovered_connectors_stack
    # An administrator reaches another's connector by its sharing alone, as anyone does.
    person = await administrator(stack, uniq)
    made = await create_connector(root, uniq("reach"), own.url, KEY_CREDENTIAL)
    connector = made["id"]
    gone = (404, out_of_reach("connector", connector))
    start = {"connector_id": connector, "way": KEY_WAY, "fields": {KEY_FIELD: "k"}}
    assert connector not in await connector_directory(person.api)
    assert await refusal_of(person.api, "GET", f"/api/connectors/{connector}") == gone
    assert await refusal_of(person.api, "POST", "/api/connections/start", json=start) == gone

    shared = await root.post(f"/api/connectors/{connector}/share", json={"with": [person.principal]})
    assert (shared["source"]["visibility"], shared["source"]["shared_with"]) == ("shared", [person.principal]), shared
    seen = (await connector_directory(person.api))[connector]
    assert seen["source"]["mine"] is False, seen
    connection = (await person.api.post("/api/connections/start", json=start))["connection_id"]

    await root.post(f"/api/connectors/{connector}/unshare")
    path = f"/api/connections/{connection}"
    acts: list[tuple[str, str, dict[str, Any] | None]] = [
        ("POST", f"{path}/reconnect", {"fields": {KEY_FIELD: "again"}}),
        ("PUT", f"{path}/sub-services", {"enabled_sub_services": ["default"]}),
        ("POST", f"{path}/share", {"with": "*"}),
    ]
    for method, act, body in acts:
        assert await refusal_of(person.api, method, act, json=body) == gone, act
    assert await refusal_of(person.api, "POST", f"{path}/list-tools") == (
        400,
        f"your connection for {made['display_name']}: {out_of_reach('connector', connector)}",
    )
    # Their own connection stays theirs to end.
    ended = await person.api.delete(path)
    assert ended["connection_id"] == connection
    assert await connections_of(person.api, connector) == []
