"""The connection acts a scenario drives over a stack's HTTP API, and the custom connectors it makes there.

Each fixture item's connector is a ``one`` connector unless the fixture says otherwise, so a scenario
first ends any connection the caller holds of it (:func:`disconnect_all`) and then makes its own.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final
from urllib.parse import parse_qs, urlparse

import httpx

from tai42_e2e.httpapi import ApiClient, refusal_of
from tai42_e2e.manifests import FIXTURE_VENDOR_CLIENT_ID, FIXTURE_VENDOR_CLIENT_SECRET, channel_account_fields
from tai42_e2e.notifications_feed import noted
from tai42_e2e.stack import TaiStack
from tai42_e2e.waiting import wait_for_async

#: The credential of a custom connector whose server asks for none.
NO_CREDENTIAL = {"kind": "none"}

#: The address of an MCP server nothing serves: a connector of it is a record no request of a case reaches.
UNSERVED_MCP_URL = "http://127.0.0.1:9/mcp"

#: The connector whose connections are the accounts of each vendor channel.
CHANNEL_CONNECTORS: Final[dict[str, str]] = {
    "whatsapp": "whatsapp",
    "telegram": "telegram",
    "slack": "slack_bot",
    "twilio": "twilio",
}


def vendor_app_path(connector_id: str) -> str:
    """The route of connector ``connector_id``'s vendor app."""
    return f"/api/connectors/{connector_id}/vendor-app"


async def set_vendor_app(
    api: ApiClient,
    connector_id: str,
    issuer: str | None = None,
    *,
    client: tuple[str, str] = (FIXTURE_VENDOR_CLIENT_ID, FIXTURE_VENDOR_CLIENT_SECRET),
) -> dict[str, Any]:
    """Set ``connector_id``'s vendor app; ``client`` defaults to the one the stub sign-in knows.

    ``issuer`` names the sign-in service; a declared sign-in's own issuer is taken where it is ``None``.
    """
    client_id, client_secret = client
    body: dict[str, Any] = {
        "client_id": client_id,
        "client_secret": client_secret,
        "token_endpoint_auth_method": "client_secret_post",
    }
    if issuer is not None:
        body["issuer"] = issuer
    return await api.put(vendor_app_path(connector_id), json=body)


async def authorize(authorize_url: str) -> dict[str, str]:
    """Follow the authorize URL to the sign-in service; its redirect's query (``code``, ``state``, ``iss``)."""
    async with httpx.AsyncClient(follow_redirects=False, timeout=30.0) as client:
        response = await client.get(authorize_url)
    assert "location" in response.headers, f"authorize answered {response.status_code}: {response.text}"
    return {key: values[0] for key, values in parse_qs(urlparse(response.headers["location"]).query).items()}


async def complete(
    api: ApiClient, redirect: dict[str, str], extras: dict[str, str] | None = None
) -> tuple[int, dict[str, Any]]:
    """Hand a sign-in's redirect query, or a sign-up page's with its ``extras``, to ``/oauth/complete``; its status and
    its ``kind``-discriminated body."""
    body: dict[str, Any] = {key: redirect[key] for key in ("code", "state", "iss", "error") if key in redirect}
    if extras is not None:
        body["extras"] = extras
    response = await api.request_raw("POST", "/api/connections/oauth/complete", json=body)
    return response.status_code, response.json()["data"]


async def connector_directory(api: ApiClient) -> dict[str, dict[str, Any]]:
    """The view of each connector in the reach of ``api``'s caller, or connectable for them, keyed by connector id."""
    listed = await api.get("/api/connectors")
    return {entry["id"]: entry for entry in listed["connectors"]}


def connector_body(name: str, url: str, credential: dict[str, Any] = NO_CREDENTIAL, **fields: Any) -> dict[str, Any]:
    """The body that makes the custom connector ``name`` over the MCP server at ``url``."""
    return {
        "name": name,
        "display_name": f"Server {name}",
        "type": "mcp-url",
        "definition": {"url": url},
        "credential": credential,
        **fields,
    }


async def create_connector(
    api: ApiClient, name: str, url: str, credential: dict[str, Any] = NO_CREDENTIAL, **fields: Any
) -> dict[str, Any]:
    """Make the custom connector ``name`` over the MCP server at ``url``, ``api``'s caller's; its view."""
    return await api.post("/api/connectors", json=connector_body(name, url, credential, **fields), expect=201)


async def connections_of(api: ApiClient, connector_id: str) -> list[dict[str, Any]]:
    """The caller's listed connections of ``connector_id`` (its own and the shared ones)."""
    listed = await api.get("/api/connections")
    return [item for item in listed["items"] if item["connector_id"] == connector_id]


async def connected_accounts(api: ApiClient, connector_id: str) -> list[str]:
    """The account of each connection of ``connector_id`` the caller lists."""
    return [item["account_identity"] for item in await connections_of(api, connector_id)]


async def connection_view(api: ApiClient, connection_id: str) -> dict[str, Any]:
    """The connection ``connection_id`` as its owner, ``api``'s caller, reads it."""
    return await api.get(f"/api/connections/{connection_id}")


async def set_connection_settings(api: ApiClient, connection_id: str, settings: dict[str, Any]) -> dict[str, Any]:
    """Give the connection ``connection_id`` ``settings`` in place of its own, as its owner; what is stored."""
    answer = await api.put(f"/api/connections/{connection_id}/settings", json={"settings": settings})
    assert answer["connection_id"] == connection_id, answer
    return answer["settings"]


async def told_out_of_use(api: ApiClient, connection_id: str, text: str, *, deadline: float = 20.0) -> None:
    """Wait until the connection stands in ``error`` with ``text`` and its owner, ``api``'s caller, is told so."""

    async def refused() -> dict[str, Any] | None:
        view = await connection_view(api, connection_id)
        return view if view["state"] == "error" else None

    view = await wait_for_async(
        refused, deadline=deadline, message=f"connection {connection_id} was not written refused"
    )
    assert view["state_text"] == text, view
    await noted(api, f"{view['account_identity']}: {text}", deadline=deadline)


async def disconnect_all(api: ApiClient, connector_id: str, owner: str) -> None:
    """End every connection of ``connector_id`` that ``owner``, ``api``'s caller, holds.

    The caller lists another principal's shared connection too, which only its owner may end.
    """
    for item in await connections_of(api, connector_id):
        if item["owner"] == owner:
            await api.delete(f"/api/connections/{item['connection_id']}")


def _start_body(connector_id: str, way: str, fields: dict[str, str] | None) -> dict[str, Any]:
    return {"connector_id": connector_id, "way": way, "fields": fields or {}}


async def start_connect(
    api: ApiClient,
    connector_id: str,
    *,
    way: str,
    fields: dict[str, str] | None = None,
    origin: str | None = None,
) -> dict[str, Any]:
    """Start a connect under ``way``: a ``form`` way's answer is the record, an ``oauth`` way's the authorize URL.

    ``origin`` is the ``Origin`` the sign-in's redirect is signed for; the request's own where ``None``.
    """
    return await api.post(
        "/api/connections/start",
        json=_start_body(connector_id, way, fields),
        headers={"Origin": origin} if origin is not None else None,
    )


async def refused_connect(api: ApiClient, connector_id: str, way: str, fields: dict[str, str]) -> tuple[int, str]:
    """The status and the error a connect under ``way`` is refused with."""
    return await refusal_of(api, "POST", "/api/connections/start", json=_start_body(connector_id, way, fields))


async def assert_connect_fails(
    stack: TaiStack, connector_id: str, way: str, fields: dict[str, str], *, logged: str
) -> None:
    """Assert a connect whose step raises is answered as the server's own error, the raise's text ``logged`` in the
    server's log, and that neither tells a value of ``fields``."""
    serve_log = stack.process("serve-a").log_path
    before = serve_log.stat().st_size

    answer = await stack.api(port=stack.port_a).request_raw(
        "POST", "/api/connections/start", json=_start_body(connector_id, way, fields)
    )

    assert (answer.status_code, answer.json()["error"]) == (500, "Internal Server Error"), answer.text

    async def told() -> str | None:
        log = serve_log.read_bytes()[before:].decode("utf-8", errors="replace")
        return log if logged in log else None

    log = await wait_for_async(told, deadline=10.0, message=f"no {logged!r} in the serve log")
    for name, value in fields.items():
        assert value not in answer.text, f"the answer tells the {name}"
        assert value not in log, f"the server's log tells the {name}"


async def reconnect(
    api: ApiClient, connection_id: str, fields: dict[str, str] | None = None, *, way: str | None = None
) -> dict[str, Any]:
    """Reconnect under ``way``, the connection's own where ``None``: the record of a form's, the page's address of a
    sign-up's."""
    body: dict[str, Any] = {"fields": fields or {}}
    if way is not None:
        body["way"] = way
    return await api.post(f"/api/connections/{connection_id}/reconnect", json=body)


async def connect_oauth(
    start_api: ApiClient,
    complete_api: ApiClient,
    connector_id: str,
    *,
    way: str = "signin",
    origin: str | None = None,
) -> str:
    """Connect under the ``oauth`` way: start on one replica, complete on another; returns the connection id."""
    started = await start_connect(start_api, connector_id, way=way, origin=origin)
    status, completed = await complete(complete_api, await authorize(started["authorize_url"]))
    assert (status, completed["kind"]) == (200, "success"), f"oauth completion failed: {completed}"
    return str(completed["connection_id"])


async def reconnect_oauth(start_api: ApiClient, complete_api: ApiClient, connection_id: str, **body: Any) -> str:
    """Reconnect under the ``oauth`` way through the sign-in service; returns the connection id."""
    started = await start_api.post(f"/api/connections/{connection_id}/reconnect", json=body)
    status, completed = await complete(complete_api, await authorize(started["authorize_url"]))
    assert (status, completed["kind"]) == (200, "success"), f"oauth completion failed: {completed}"
    return str(completed["connection_id"])


async def connect_shared(api: ApiClient, connector_id: str, way: str, fields: dict[str, str]) -> str:
    """Connect under the ``form`` way ``way`` and share the connection with the deployment; returns its id.

    ``api`` acts as an administrator signed in: no key shares with everyone."""
    record = await start_connect(api, connector_id, way=way, fields=fields)
    await api.post(f"/api/connections/{record['connection_id']}/share", json={"with": "*"})
    return str(record["connection_id"])


async def connect_channel_account(api: ApiClient, channel: str, account: str | None = None) -> dict[str, Any]:
    """Connect ``channel``'s ``account``, its default one where ``None``, ``api``'s caller's; the record."""
    fields = channel_account_fields(channel, account)
    return await start_connect(api, CHANNEL_CONNECTORS[channel], way="paste", fields=fields)


async def connect_channel_accounts(api: ApiClient, accounts: Mapping[str, tuple[str | None, ...]]) -> dict[str, str]:
    """Connect each account ``accounts`` names per channel; per channel, the id of its first one's connection.

    Accounts of a channel whose fields are the same are one, connected once."""
    first: dict[str, str] = {}
    for channel, named in accounts.items():
        distinct: dict[tuple[str, ...], str | None] = {}
        for account in named:
            distinct.setdefault(tuple(channel_account_fields(channel, account).values()), account)
        records = [await connect_channel_account(api, channel, account) for account in distinct.values()]
        first[channel] = str(records[0]["connection_id"])
    return first


async def _standing_connection(api: ApiClient, channel: str, account: str) -> str | None:
    """The id of the listed connection whose account is ``channel``'s ``account``."""
    for connection in await connections_of(api, CHANNEL_CONNECTORS[channel]):
        if connection["account_identity"] == account:
            return str(connection["connection_id"])
    return None


async def account_connection(api: ApiClient, channel: str, account: str) -> str:
    """The id of the connection standing for ``channel``'s ``account``."""
    standing = await _standing_connection(api, channel, account)
    assert standing is not None, f"no connection of {channel} stands for {account}"
    return standing


async def connected_account(api: ApiClient, channel: str, account: str) -> str:
    """The id of the connection standing for ``channel``'s ``account``, connected now where none does."""
    standing = await _standing_connection(api, channel, account)
    return standing or str((await connect_channel_account(api, channel, account))["connection_id"])


async def name_default_connections(api: ApiClient, connections: Mapping[str, str]) -> None:
    """Have a send with no sender go out from the connection ``connections`` names for its channel, on every worker."""
    env = {
        f"CHANNEL_{channel.upper().replace('-', '_')}_DEFAULT_CONNECTION": connection_id
        for channel, connection_id in connections.items()
    }
    fanout = (await api.post("/api/config/env", json={"env": env}))["fanout"]
    assert all(result["outcome"] == "applied" for result in fanout["results"]), fanout


async def name_default_connection(api: ApiClient, channel: str, connection_id: str) -> None:
    """Have a send on ``channel`` with no sender go out from ``connection_id``, on every worker."""
    await name_default_connections(api, {channel: connection_id})
