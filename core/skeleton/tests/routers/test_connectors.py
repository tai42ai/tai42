"""The connectors' routes: their door and tier, a body read into its operation's arguments, and a refused one that
repeats no secret."""

from __future__ import annotations

import json
from typing import Any

import pytest
from tai42_contract.connectors.types import FormCredential

import tai42_skeleton.routers.connectors as router
from tai42_skeleton.app.route_registry.scan import load_api_routes
from tai42_skeleton.connectors.custom.save import GivenOAuth

from .._http_responses import response_json
from ._json_body_stand_in import json_body_stand_in

SECRET = "route-secret-value-123"
_ID = "/api/connectors/{connector_id}"
_TIERS = {
    ("GET", "/api/connectors"): "read",
    ("POST", "/api/connectors"): "write",
    ("POST", "/api/connectors/discover"): "write",
    ("GET", _ID): "read",
    ("PUT", _ID): "write",
    ("DELETE", _ID): "write",
    ("POST", f"{_ID}/share"): "write",
    ("POST", f"{_ID}/unshare"): "write",
    ("PUT", f"{_ID}/vendor-app"): "fenced",
    ("GET", f"{_ID}/vendor-app"): "fenced",
    ("DELETE", f"{_ID}/vendor-app"): "fenced",
    ("GET", f"{_ID}/vendor-app/discovery"): "fenced",
}
_CREATE = {
    "name": "relay",
    "display_name": "Relay",
    "type": "mcp-url",
    "definition": {"url": "https://mcp.acme.test/mcp"},
    "credential": {"kind": "none"},
}


def test_each_route_stands_under_the_connectors_door_at_its_tier() -> None:
    routes = [meta for meta in load_api_routes() if meta.path.startswith("/api/connectors")]
    assert {(method, meta.path): meta.action for meta in routes for method in meta.methods} == _TIERS
    assert {(meta.door, meta.authed, tuple(meta.tags)) for meta in routes} == {
        ("api:connectors", True, ("connectors",))
    }


async def test_a_create_s_body_is_the_operation_s_arguments() -> None:
    credential = {"kind": "oauth", "client": {"client_id": "own", "client_secret": SECRET}}
    given = await router._extract_create(json_body_stand_in({**_CREATE, "credential": credential, "with": ["bob"]}))
    assert given.keys() == {"name", "display_name", "type", "definition", "credential", "share_with"}
    assert given["share_with"] == ["bob"]
    assert isinstance(given["credential"], GivenOAuth)
    assert SECRET not in repr(given)


async def test_an_edit_s_body_keeps_what_was_not_sent_apart_from_a_null() -> None:
    fields = {"kind": "form", "fields": [{"name": "X-Key", "label": "Key"}]}
    given = await router._extract_edit(
        json_body_stand_in({"runs_as": None, "session_ttl_seconds": 60, "credential": fields}, connector_id="relay")
    )
    assert given == {"runs_as": None, "session_ttl_seconds": 60, "credential": FormCredential.model_validate(fields)}


@pytest.mark.parametrize(
    ("body", "text"),
    [
        ({**_CREATE, "secret_note": SECRET}, "Extra inputs are not permitted"),
        (
            {**_CREATE, "credential": {"kind": "none", "client": {"client_id": "own", "client_secret": SECRET}}},
            "client is given with an oauth credential alone",
        ),
        (
            {
                **_CREATE,
                "credential": {"kind": "form", "fields": [{"name": "K", "label": "a"}, {"name": "K", "label": "b"}]},
            },
            "field K is declared twice",
        ),
        ({**_CREATE, "credential": {"kind": "form", "fields": []}}, "a form credential declares at least one field"),
    ],
    ids=["unknown-field", "client-without-a-sign-in", "field-twice", "no-field"],
)
@pytest.mark.usefixtures("http_edge")
async def test_a_refused_create_names_what_is_wrong_and_no_secret(body: dict[str, Any], text: str) -> None:
    resp = await router.create_connector(json_body_stand_in(body))
    answer = json.dumps(response_json(resp))
    assert resp.status_code == 400, answer
    assert text in answer
    assert SECRET not in answer


@pytest.mark.parametrize("body", [{}, {"with": []}, {"with": "bob"}])
@pytest.mark.usefixtures("http_edge")
async def test_a_share_with_nobody_is_a_400(body: dict[str, Any]) -> None:
    resp = await router.share_connector(json_body_stand_in(body, connector_id="relay"))
    assert resp.status_code == 400, response_json(resp)
