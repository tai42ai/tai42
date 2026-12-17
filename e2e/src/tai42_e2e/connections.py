"""The connection acts a scenario drives over a stack's HTTP API.

Each fixture item's connector is a ``one`` connector unless the fixture says otherwise, so a scenario
first ends any connection the caller holds of it (:func:`disconnect_all`) and then makes its own.
"""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.manifests import FIXTURE_VENDOR_CLIENT_ID, FIXTURE_VENDOR_CLIENT_SECRET


def vendor_app_path(item: str, connector_id: str) -> str:
    """The marketplace route of ``item``'s connector ``connector_id``'s vendor app."""
    return f"/api/marketplace/items/{item}/connectors/{connector_id}/vendor-app"


async def set_vendor_app(
    api: ApiClient,
    item: str,
    connector_id: str,
    issuer: str | None = None,
    *,
    client: tuple[str, str] = (FIXTURE_VENDOR_CLIENT_ID, FIXTURE_VENDOR_CLIENT_SECRET),
) -> dict[str, Any]:
    """Set ``connector_id``'s vendor app through the marketplace; ``client`` defaults to the one the stub sign-in knows.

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
    return await api.put(vendor_app_path(item, connector_id), json=body)


async def authorize(authorize_url: str) -> dict[str, str]:
    """Follow the authorize URL to the sign-in service; its redirect's query (``code``, ``state``, ``iss``)."""
    async with httpx.AsyncClient(follow_redirects=False, timeout=30.0) as client:
        response = await client.get(authorize_url)
    assert "location" in response.headers, f"authorize answered {response.status_code}: {response.text}"
    return {key: values[0] for key, values in parse_qs(urlparse(response.headers["location"]).query).items()}


async def complete(api: ApiClient, redirect: dict[str, str]) -> tuple[int, dict[str, Any]]:
    """Hand a sign-in's redirect query to ``/oauth/complete``; its status and its ``kind``-discriminated body."""
    body = {key: redirect[key] for key in ("code", "state", "iss", "error") if key in redirect}
    response = await api.request_raw("POST", "/api/connections/oauth/complete", json=body)
    return response.status_code, response.json()["data"]


async def connector_directory(api: ApiClient) -> dict[str, dict[str, Any]]:
    """The connectors directory ``api``'s caller is served, keyed by connector id."""
    listed = await api.get("/api/connections/connectors")
    return {entry["id"]: entry for entry in listed["connectors"]}


async def connections_of(api: ApiClient, connector_id: str) -> list[dict[str, Any]]:
    """The caller's listed connections of ``connector_id`` (its own and the shared ones)."""
    listed = await api.get("/api/connections")
    return [item for item in listed["items"] if item["connector_id"] == connector_id]


async def disconnect_all(api: ApiClient, connector_id: str, owner: str) -> None:
    """End every connection of ``connector_id`` that ``owner``, ``api``'s caller, holds.

    The caller lists another principal's shared connection too, which only its owner may end.
    """
    for item in await connections_of(api, connector_id):
        if item["owner"] == owner:
            await api.delete(f"/api/connections/{item['connection_id']}")


async def start_connect(
    api: ApiClient,
    connector_id: str,
    *,
    way: str | None = None,
    fields: dict[str, str] | None = None,
    origin: str | None = None,
) -> dict[str, Any]:
    """Start a connect: a ``form`` way's answer is the record, an ``oauth`` way's the authorize URL.

    ``origin`` is the ``Origin`` the sign-in's redirect is signed for; the request's own where ``None``.
    """
    body: dict[str, Any] = {"connector_id": connector_id, "fields": fields or {}}
    if way is not None:
        body["way"] = way
    return await api.post(
        "/api/connections/start", json=body, headers={"Origin": origin} if origin is not None else None
    )


async def connect_oauth(
    start_api: ApiClient,
    complete_api: ApiClient,
    connector_id: str,
    *,
    way: str | None = None,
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


async def connect_shared(api: ApiClient, connector_id: str, fields: dict[str, str]) -> str:
    """Connect under a ``form`` way and share the connection with the deployment; returns its id."""
    record = await start_connect(api, connector_id, fields=fields)
    await api.post(f"/api/connections/{record['connection_id']}/share", json={"with": "*"})
    return str(record["connection_id"])


def fallback_credential(way: str, fields: dict[str, str]) -> str:
    """A sign-in fall-back setting's value: one credential ``{way, fields}`` of the kind's sign-in connector."""
    return json.dumps({"way": way, "fields": fields})
