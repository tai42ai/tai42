"""A connector's ways: the directory lists them, a connect names one, a reconnect re-runs or re-makes.

The ``e2e_twoway`` fixture item's connector declares two ways: ``key`` (a ``form`` way of one secret
field) and ``signin`` (an ``oauth`` way over the stub sign-in service). A connect names one of them;
a body naming none, a way the connector does not declare, or a field of the other way is refused. A
reconnect with no way re-runs the recorded way; one naming the other way re-makes the connection
under it, its id kept, and a grant left behind is revoked at the sign-in service — the answer recorded
as the connection's ``vendor_revocation``. The one-way fixture items' connects name no way.
"""

from __future__ import annotations

from typing import Any

import pytest
from tai42_skeleton.access_control.user import DEPLOYMENT_PRINCIPAL

from tai42_e2e.connections import (
    connect_oauth,
    connector_directory,
    disconnect_all,
    reconnect_oauth,
    set_vendor_app,
    start_connect,
)
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.manifests import NOAUTH_ALPHA_CONNECTOR, TWO_WAY_CONNECTOR, WIDGETS_CONNECTOR
from tai42_e2e.oauth_idp import OAuthIdp
from tai42_e2e.stack import TaiStack

pytestmark = pytest.mark.needs(
    "kind:connectors",
    "mutable",
    "helper:idp",
    "topology:replicas",
    "setting:manifest:connectors=e2e_twoway",
    "setting:CONNECTORS_REDIRECT_URI_ALLOWLIST=stack-origins",
)


async def _refusal(api: ApiClient, path: str, body: dict[str, Any]) -> tuple[int, str]:
    response = await api.request_raw("POST", path, json=body)
    return response.status_code, response.json().get("error", "")


async def test_the_directory_lists_both_ways_and_a_connect_names_one(
    connections_stack: TaiStack, oauth_idp: OAuthIdp
) -> None:
    api_a = connections_stack.api(port=connections_stack.port_a)
    api_b = connections_stack.api(port=connections_stack.port_b)
    directory = await connector_directory(api_a)
    key, signin = directory[TWO_WAY_CONNECTOR]["ways"]
    assert (key["id"], key["label"], key["kind"]) == ("key", "API key", "form"), key
    assert [(field["key"], field["secret"]) for field in key["fields"]] == [("e2e_api_key", True)], key
    assert (signin["id"], signin["label"], signin["kind"], signin["fields"]) == ("signin", "Sign in", "oauth", [])
    await disconnect_all(api_a, TWO_WAY_CONNECTOR, DEPLOYMENT_PRINCIPAL)

    for body, error in (
        (
            {"connector_id": TWO_WAY_CONNECTOR},
            f"connector {TWO_WAY_CONNECTOR} declares 2 ways; name one in way: key (API key), signin (Sign in)",
        ),
        ({"connector_id": TWO_WAY_CONNECTOR, "way": "nope"}, f"connector {TWO_WAY_CONNECTOR} declares no way nope"),
        (
            {"connector_id": TWO_WAY_CONNECTOR, "way": "signin", "fields": {"e2e_api_key": "x"}},
            "e2e_api_key is not a field of way signin",
        ),
    ):
        assert await _refusal(api_a, "/api/connections/start", body) == (400, error), body

    form = await start_connect(api_a, TWO_WAY_CONNECTOR, way="key", fields={"e2e_api_key": "SENTINEL-key"})
    assert (form["way"], form["kind"]) == ("key", "form"), form
    assert "SENTINEL-key" not in str(form)
    await api_a.delete(f"/api/connections/{form['connection_id']}")

    await set_vendor_app(api_a, TWO_WAY_CONNECTOR, TWO_WAY_CONNECTOR, oauth_idp.base_url)
    connection_id = await connect_oauth(api_a, api_b, TWO_WAY_CONNECTOR, way="signin")
    view = await api_a.get(f"/api/connections/{connection_id}")
    assert (view["way"], view["kind"], view["state"]) == ("signin", "oauth", "connected"), view
    await api_a.delete(f"/api/connections/{connection_id}")


async def test_the_one_way_items_connect_with_no_way_named(connections_stack: TaiStack) -> None:
    api = connections_stack.api(port=connections_stack.port_a)
    for connector_id, fields, way in (
        (NOAUTH_ALPHA_CONNECTOR, {}, "open"),
        (WIDGETS_CONNECTOR, {"e2e_api_key": "SENTINEL-widgets"}, "key"),
    ):
        await disconnect_all(api, connector_id, DEPLOYMENT_PRINCIPAL)
        record = await start_connect(api, connector_id, fields=fields)
        assert record["way"] == way, record
        await api.delete(f"/api/connections/{record['connection_id']}")


@pytest.mark.timeout(240)
async def test_a_reconnect_re_runs_the_recorded_way_or_re_makes_the_connection_under_another(
    connections_stack: TaiStack, oauth_idp: OAuthIdp
) -> None:
    api_a = connections_stack.api(port=connections_stack.port_a)
    api_b = connections_stack.api(port=connections_stack.port_b)
    await set_vendor_app(api_a, TWO_WAY_CONNECTOR, TWO_WAY_CONNECTOR, oauth_idp.base_url)
    await disconnect_all(api_a, TWO_WAY_CONNECTOR, DEPLOYMENT_PRINCIPAL)
    connection_id = await connect_oauth(api_a, api_b, TWO_WAY_CONNECTOR, way="signin")
    reconnect = f"/api/connections/{connection_id}/reconnect"

    # A reconnect with no way re-runs the recorded ``oauth`` way on the same record.
    assert await reconnect_oauth(api_a, api_b, connection_id) == connection_id

    # Naming the ``form`` way re-makes the record under it: the grant it leaves is revoked at the sign-in service.
    revoked = len(oauth_idp.revoked_tokens)
    remade = await api_a.post(reconnect, json={"way": "key", "fields": {"e2e_api_key": "SENTINEL-first"}})
    assert (remade["connection_id"], remade["way"], remade["kind"]) == (connection_id, "key", "form"), remade
    assert remade["vendor_revocation"] == "revoked", remade
    assert len(oauth_idp.revoked_tokens) > revoked

    # A reconnect with no way re-runs the recorded ``form`` way: its values replaced, the record kept.
    again = await api_a.post(reconnect, json={"fields": {"e2e_api_key": "SENTINEL-second"}})
    assert (again["connection_id"], again["way"], again["kind"]) == (connection_id, "key", "form"), again
    assert await _refusal(api_a, reconnect, {"way": "key", "fields": {"nope": "x"}}) == (
        400,
        "nope is not a field of way key",
    )

    # Naming the ``oauth`` way re-makes it under the sign-in again.
    assert await reconnect_oauth(api_a, api_b, connection_id, way="signin") == connection_id
    view = await api_a.get(f"/api/connections/{connection_id}")
    assert (view["way"], view["kind"], view["state"]) == ("signin", "oauth", "connected"), view

    # A sign-in service that refuses the revocation: the re-make goes on, the answer recorded as failed.
    oauth_idp.set_refuse_revocation(True)
    try:
        refused = await api_a.post(reconnect, json={"way": "key", "fields": {"e2e_api_key": "SENTINEL-third"}})
    finally:
        oauth_idp.set_refuse_revocation(False)
    assert (refused["way"], refused["vendor_revocation"]) == ("key", "failed"), refused
    assert (await api_a.get(f"/api/connections/{connection_id}"))["vendor_revocation"] == "failed"

    await api_a.delete(f"/api/connections/{connection_id}")
