"""Connection door hardening, a connection's own settings, and a pick on a connector's server kept across a reconnect.

A syntactically malformed connection id (not a UUID) keys no record, so the read and delete doors
answer a plain 404 — never a 500 that would leak the store's shape as an oracle. A request-body
validation failure returns the failing field PATHS with the submitted VALUES stripped: a rejected
field value must never ride the 400 body. A tool pick written on the connector's server through
the tool-filter write survives a reconnect and the end of a connection of its connector.

A connection's own settings take the shape its connector declares: a write replaces all it held, an empty one
clears it, a refused one leaves it as it was, and a reconnect keeps it.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from tai42_skeleton.access_control.deployment import DEPLOYMENT_PRINCIPAL

from tai42_e2e.connections import (
    connect_oauth,
    connection_view,
    connector_directory,
    disconnect_all,
    reconnect,
    reconnect_oauth,
    set_connection_settings,
    set_vendor_app,
    start_connect,
)
from tai42_e2e.httpapi import ApiClient, refusal_of
from tai42_e2e.manifests import IDP_CONNECTOR, TOOL_CONNECTOR
from tai42_e2e.oauth_idp import OAuthIdp
from tai42_e2e.stack import TaiStack
from tai42_e2e_fixtures.connection_steps import MARKS_REFUSAL
from tai42_e2e_kinds.names import EXTERNAL_CHANNEL, EXTERNAL_CONNECTOR, EXTERNAL_FORM_FIELD, EXTERNAL_FORM_WAY
from tai42_e2e_waiting import wait_for_async

pytestmark = pytest.mark.needs("kind:connectors")

# Not a UUID — the store rejects it before any lookup, so it is indistinguishable from a
# genuine miss (both 404).
_MALFORMED_ID = "not-a-valid-uuid"


async def test_malformed_connection_id_is_404_on_read_delete_and_settings(connections_stack: TaiStack) -> None:
    api = connections_stack.api(port=connections_stack.port_a)

    read = await api.request_raw("GET", f"/api/connections/{_MALFORMED_ID}")
    assert read.status_code == 404, read.text
    assert read.json()["error"] == "connection not found"

    delete = await api.request_raw("DELETE", f"/api/connections/{_MALFORMED_ID}")
    assert delete.status_code == 404, delete.text
    assert delete.json()["error"] == "connection not found"

    settings = await refusal_of(api, "PUT", f"/api/connections/{_MALFORMED_ID}/settings", json={"settings": {}})
    assert settings == (404, "connection not found")


async def test_start_connect_validation_body_carries_field_paths_not_values(connections_stack: TaiStack) -> None:
    api = connections_stack.api(port=connections_stack.port_a)
    # A rejected field value shaped like a secret; it must NOT appear anywhere in the body.
    secret = "SENTINEL-SECRET-VALUE-9f3ab2"

    resp = await api.request_raw(
        "POST",
        "/api/connections/start",
        # ``fields`` is dict[str, str]; a list value fails validation on that field.
        json={"connector_id": "e2e_widgets", "way": "key", "fields": {"e2e_api_key": [secret]}},
    )
    assert resp.status_code == 400, resp.text
    body = resp.json()
    assert body["error"] == "invalid request body", body
    fields = body["fields"]
    assert isinstance(fields, list), body
    assert fields, body
    # Every entry names WHICH field failed and HOW — a dotted loc + a pydantic error type,
    # nothing else (no ``input``/``ctx`` that could carry the value).
    assert all(set(entry) == {"loc", "type"} for entry in fields), fields
    assert any("fields" in entry["loc"] and "e2e_api_key" in entry["loc"] for entry in fields), fields
    assert secret not in resp.text, resp.text


_OWN_SETTINGS = pytest.mark.needs("mutable", "topology:replicas", "setting:manifest:connectors=e2e_external")


async def _connected(api: ApiClient, account: str) -> str:
    fields = {EXTERNAL_FORM_FIELD: account}
    made = await start_connect(api, EXTERNAL_CONNECTOR, way=EXTERNAL_FORM_WAY, fields=fields)
    assert made["settings"] == {}, made
    return str(made["connection_id"])


@_OWN_SETTINGS
async def test_a_connections_own_settings_are_replaced_whole_kept_by_a_reconnect_and_cleared(
    connections_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api_a = connections_stack.api(port=connections_stack.port_a)
    api_b = connections_stack.api(port=connections_stack.port_b)
    schema = (await connector_directory(api_a))[EXTERNAL_CONNECTOR]["connection_settings_schema"]
    assert set(schema["properties"]) == {"low_mark", "high_mark"}, schema
    account = uniq("account")
    connection_id, beside = await _connected(api_a, account), await _connected(api_a, uniq("beside"))

    async def stands(settings: dict[str, int]) -> None:
        for api in (api_a, api_b):
            assert (await connection_view(api, connection_id))["settings"] == settings

    both = {"low_mark": 2, "high_mark": 5}
    assert await set_connection_settings(api_a, connection_id, both) == both
    await stands(both)
    # A member given as null is as one left out.
    assert await set_connection_settings(api_b, connection_id, {"low_mark": None, "high_mark": 7}) == {"high_mark": 7}
    await stands({"high_mark": 7})

    remade = await reconnect(api_a, connection_id, {EXTERNAL_FORM_FIELD: account})
    assert (remade["connection_id"], remade["settings"]) == (connection_id, {"high_mark": 7}), remade
    await stands({"high_mark": 7})

    assert await set_connection_settings(api_a, connection_id, {}) == {}
    await stands({})
    assert (await connection_view(api_a, beside))["settings"] == {}


@_OWN_SETTINGS
@pytest.mark.parametrize(
    ("settings", "refusal"),
    [
        ({"colour": 1}, f"settings are not valid for {EXTERNAL_CHANNEL}: unknown field colour"),
        ({"low_mark": 0}, f"settings are not valid for {EXTERNAL_CHANNEL}: low_mark: Input should be greater than 0"),
        ({"low_mark": 6, "high_mark": 5}, MARKS_REFUSAL),
    ],
    ids=["unknown", "out-of-range", "connector-rule"],
)
async def test_settings_the_connector_does_not_take_are_refused_and_the_stored_ones_stand(
    connections_stack: TaiStack, uniq: Callable[[str], str], settings: dict[str, Any], refusal: str
) -> None:
    api = connections_stack.api(port=connections_stack.port_a)
    connection_id = await _connected(api, uniq("account"))
    held = await set_connection_settings(api, connection_id, {"high_mark": 5})

    path = f"/api/connections/{connection_id}/settings"
    assert await refusal_of(api, "PUT", path, json={"settings": settings}) == (400, refusal)

    assert (await connection_view(api, connection_id))["settings"] == held == {"high_mark": 5}


@pytest.mark.needs("mutable", "setting:manifest:connectors=e2e_tool")
async def test_a_connector_that_declares_no_settings_takes_none(connections_stack: TaiStack) -> None:
    api = connections_stack.api(port=connections_stack.port_a)
    listed = (await connector_directory(api))[TOOL_CONNECTOR]
    assert listed["connection_settings_schema"] is None
    await disconnect_all(api, TOOL_CONNECTOR, DEPLOYMENT_PRINCIPAL)
    made = await start_connect(api, TOOL_CONNECTOR, way="token", fields={"token": "any"})
    path = f"/api/connections/{made['connection_id']}"

    refused = await refusal_of(api, "PUT", f"{path}/settings", json={"settings": {"low_mark": 1}})

    said = f"a {listed['noun']['one']} for {listed['display_name']} has no settings of its own"
    assert refused == (400, said)
    await api.delete(path)


# How long a pick written on one replica may take to be bound on the other.
_REBIND_S = 60.0


@pytest.mark.needs(
    "mutable",
    "helper:idp",
    "topology:replicas",
    "setting:manifest:connectors=e2e_idp",
    "setting:CONNECTORS_REDIRECT_URI_ALLOWLIST=stack-origins",
    "setting:managed-mcp-server",
)
@pytest.mark.timeout(300)
async def test_a_pick_on_a_connectors_server_survives_a_reconnect(
    connections_stack: TaiStack, oauth_idp: OAuthIdp
) -> None:
    api_a = connections_stack.api(port=connections_stack.port_a)
    api_b = connections_stack.api(port=connections_stack.port_b)
    unpicked = f"{IDP_CONNECTOR}__reflect_env"
    kept = {f"{IDP_CONNECTOR}__ping", f"{IDP_CONNECTOR}__echo"}

    await set_vendor_app(api_a, IDP_CONNECTOR, oauth_idp.base_url)
    await disconnect_all(api_a, IDP_CONNECTOR, DEPLOYMENT_PRINCIPAL)
    connection_id = await connect_oauth(api_a, api_b, IDP_CONNECTOR)

    async def bound_on_both(present: set[str], absent: set[str]) -> None:
        for api in (api_a, api_b):

            async def settled(api: ApiClient = api) -> bool:
                names = set(await api.get("/api/tools"))
                return present <= names and not (absent & names)

            await wait_for_async(settled, deadline=_REBIND_S, message=f"tools never read {present} without {absent}")

    await bound_on_both(kept | {unpicked}, set())

    pick = f"/api/mcp-config/entries/{IDP_CONNECTOR}/tool-filter"
    await api_a.put(pick, json={"include": [], "exclude": [unpicked]})
    try:
        await bound_on_both(kept, {unpicked})

        await reconnect_oauth(api_a, api_b, connection_id)
        await bound_on_both(kept, {unpicked})

        # The pick is the connector's server's: it outlives the connection.
        await api_a.delete(f"/api/connections/{connection_id}")
        await bound_on_both(kept, {unpicked})
    finally:
        await api_a.put(pick, json={"include": [], "exclude": []})
    await bound_on_both(kept | {unpicked}, set())
