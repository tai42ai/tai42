"""The marketplace's connector routes: their door and action class, the vendor-app routes' 404 and 400, and the
client secret kept out of every answer."""

from __future__ import annotations

import json

import pytest

import tai42_skeleton.routers.marketplace as router
from tai42_skeleton.app.route_registry import load_all_routes
from tai42_skeleton.connectors.providers import registry

from .._http_responses import response_data, response_json
from ..connectors.conftest import client_store_fake as client_store_fake
from ..connectors.conftest import crypto_env as crypto_env
from ..connectors.conftest import install, make_form_stdio_descriptor, make_oauth_descriptor
from ._json_body_stand_in import json_body_stand_in

# These tests call the route handlers below the HTTP edge a request runs under.
pytestmark = pytest.mark.usefixtures("http_edge")

_VENDOR_APP = "/api/marketplace/items/{item}/connectors/{connector}/vendor-app"
_DOOR_ROUTES = {
    ("POST", "/api/marketplace/discover"),
    ("PUT", _VENDOR_APP),
    ("GET", _VENDOR_APP),
    ("DELETE", _VENDOR_APP),
    ("GET", f"{_VENDOR_APP}/discovery"),
}

SECRET = "route-secret-value-123"


@pytest.fixture(autouse=True)
def _installed(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", "x")
    install(make_oauth_descriptor(), make_form_stdio_descriptor())
    yield
    registry.reset_registry()


def test_the_connector_routes_are_the_marketplace_door_s_authed_and_fenced() -> None:
    routes = {(method, meta.path): meta for meta in load_all_routes() for method in meta.methods}
    for route in _DOOR_ROUTES:
        assert route in routes, f"{route} is not registered"
        assert routes[route].authed, route
        assert routes[route].action == "fenced", route
        assert routes[route].door == "api:marketplace", route


async def test_a_vendor_app_of_a_connector_no_installed_item_ships_is_a_404() -> None:
    resp = await router.get_vendor_app(json_body_stand_in(item="acme", connector="nope"))
    assert resp.status_code == 404, response_json(resp)
    resp = await router.put_vendor_app(json_body_stand_in({"client_id": "app"}, item="other", connector="acme"))
    assert resp.status_code == 404, response_json(resp)


async def test_a_vendor_app_of_a_connector_with_no_oauth_way_is_a_400() -> None:
    resp = await router.get_vendor_app(json_body_stand_in(item="widgets", connector="widgets"))
    assert resp.status_code == 400, response_json(resp)
    assert "takes no vendor app" in json.dumps(response_json(resp))


async def test_a_vendor_app_body_that_is_not_a_client_is_a_400() -> None:
    resp = await router.put_vendor_app(json_body_stand_in({"client_secret": SECRET}, item="acme", connector="acme"))
    assert resp.status_code == 400, response_json(resp)
    assert SECRET not in json.dumps(response_json(resp))


async def test_a_vendor_app_answer_never_echoes_the_secret(client_store_fake) -> None:
    resp = await router.put_vendor_app(
        json_body_stand_in({"client_id": "app", "client_secret": SECRET}, item="acme", connector="acme")
    )
    assert resp.status_code == 200, response_json(resp)
    data = response_data(resp)
    assert data["secret_set"] is True
    assert SECRET not in json.dumps(response_json(resp))
    read = response_data(await router.get_vendor_app(json_body_stand_in(item="acme", connector="acme")))
    assert read == data
