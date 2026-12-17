"""Connection door hardening, and a pick on an item's managed entry kept across a reconnect.

A syntactically malformed connection id (not a UUID) keys no record, so the read and delete doors
answer a plain 404 — never a 500 that would leak the store's shape as an oracle. A request-body
validation failure returns the failing field PATHS with the submitted VALUES stripped: a rejected
field value must never ride the 400 body. A tool pick written on the item's managed entry through
the tool-filter write survives a reconnect of a connection of its connector.
"""

from __future__ import annotations

import pytest
from tai42_skeleton.access_control.user import DEPLOYMENT_PRINCIPAL

from tai42_e2e.connections import connect_oauth, disconnect_all, reconnect_oauth, set_vendor_app
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.manifests import IDP_CONNECTOR
from tai42_e2e.oauth_idp import OAuthIdp
from tai42_e2e.stack import TaiStack
from tai42_e2e.waiting import wait_for_async

pytestmark = pytest.mark.needs("kind:connectors")

# Not a UUID — the store rejects it before any lookup, so it is indistinguishable from a
# genuine miss (both 404).
_MALFORMED_ID = "not-a-valid-uuid"


async def test_malformed_connection_id_is_404_on_read_and_delete(connections_stack: TaiStack) -> None:
    api = connections_stack.api(port=connections_stack.port_a)

    read = await api.request_raw("GET", f"/api/connections/{_MALFORMED_ID}")
    assert read.status_code == 404, read.text
    assert read.json()["error"] == "connection not found"

    delete = await api.request_raw("DELETE", f"/api/connections/{_MALFORMED_ID}")
    assert delete.status_code == 404, delete.text
    assert delete.json()["error"] == "connection not found"


async def test_start_connect_validation_body_carries_field_paths_not_values(connections_stack: TaiStack) -> None:
    api = connections_stack.api(port=connections_stack.port_a)
    # A rejected field value shaped like a secret; it must NOT appear anywhere in the body.
    secret = "SENTINEL-SECRET-VALUE-9f3ab2"

    resp = await api.request_raw(
        "POST",
        "/api/connections/start",
        # ``fields`` is dict[str, str]; a list value fails validation on that field.
        json={"connector_id": "e2e_widgets", "fields": {"e2e_api_key": [secret]}},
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


# How long a manifest write on one replica may take to be bound on the other.
_REBIND_S = 60.0


async def _entry(api: ApiClient, title: str) -> dict:
    manifest = await api.get("/api/manifest")
    return next(item for item in manifest["mcp"] if item["title"] == title)


@pytest.mark.needs(
    "mutable",
    "helper:idp",
    "topology:replicas",
    "setting:manifest:connectors=e2e_idp",
    "setting:CONNECTORS_REDIRECT_URI_ALLOWLIST=stack-origins",
    "setting:managed-mcp-server",
)
@pytest.mark.timeout(300)
async def test_a_pick_on_an_items_managed_entry_survives_a_reconnect(
    connections_stack: TaiStack, oauth_idp: OAuthIdp
) -> None:
    api_a = connections_stack.api(port=connections_stack.port_a)
    api_b = connections_stack.api(port=connections_stack.port_b)
    title = f"{IDP_CONNECTOR}_default"
    unpicked = f"{title}_reflect_env"
    kept = {f"{title}_ping", f"{title}_echo"}

    await set_vendor_app(api_a, IDP_CONNECTOR, IDP_CONNECTOR, oauth_idp.base_url)
    await disconnect_all(api_a, IDP_CONNECTOR, DEPLOYMENT_PRINCIPAL)
    connection_id = await connect_oauth(api_a, api_b, IDP_CONNECTOR)

    async def bound_on_both(present: set[str], absent: set[str]) -> None:
        for api in (api_a, api_b):

            async def settled(api: ApiClient = api) -> bool:
                names = set(await api.get("/api/tools"))
                return present <= names and not (absent & names)

            await wait_for_async(settled, deadline=_REBIND_S, message=f"tools never read {present} without {absent}")

    await bound_on_both(kept | {unpicked}, set())

    await api_a.put(f"/api/mcp-config/entries/{title}/tool-filter", json={"include": [], "exclude": [unpicked]})
    await bound_on_both(kept, {unpicked})

    await reconnect_oauth(api_a, api_b, connection_id)

    for api in (api_a, api_b):
        entry = await _entry(api, title)
        assert (entry.get("include", []), entry.get("exclude", [])) == ([], [unpicked]), entry
        # The entry is one for everyone: it names the connector and the sub-service, never a connection.
        assert entry["managed"] == {"connector_id": IDP_CONNECTOR, "sub_service": "default"}, entry
    await bound_on_both(kept, {unpicked})

    await api_a.delete(f"/api/connections/{connection_id}")
