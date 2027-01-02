"""Sub-MCP router: JSON-safe route listing, register, and unregister."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest
from starlette.requests import Request
from tai42_contract.app import tai42_app
from tai42_contract.sub_mcp import RouteConfig

from tai42_skeleton.app.boot_rules import SERVE_WORKERS_VAR
from tai42_skeleton.routers import sub_mcp as router

from .._fakes.access_control_gate import set_access_control
from .._http_requests import http_request, path_params_request
from .._http_responses import response_data, response_error, response_json
from ..access_control.conftest import install_access_control_redis


def _body_req(body: bytes) -> Request:
    return http_request("POST", "/api/sub-mcp", body=body, after_body="disconnect")


class _FakeRouter:
    def __init__(self, routes: dict[str, RouteConfig]):
        self.routes = routes
        self.registered: list[tuple] = []
        self.unregistered: list[str] = []
        # Set by the ``install`` fixture to the per-test in-memory store, so a test
        # can assert what the store-first service persisted.
        self.store: Any = None
        # Set by the ``install`` fixture to the per-test FakeRedis backing the policy
        # version counter, so a test can assert a mount mutation bumped the version.
        self.redis: Any = None

    async def bind_route(self, slug, tools, transport="http"):
        self.registered.append((slug, tools, transport))
        self.routes[slug] = RouteConfig(tools=tools, transport=transport)

    async def unregister_sub_mcp_app(self, slug):
        self.unregistered.append(slug)
        self.routes.pop(slug, None)


class _FakeTools:
    def __init__(self, registered):
        self._registered = set(registered)

    async def get_tools(self):
        return {name: SimpleNamespace(name=name) for name in self._registered}

    async def has_tool(self, key):
        return key in self._registered


@pytest.fixture
def install(monkeypatch, serve_tools, bind_sub_mcp_router):
    """Install a fake router + a FRESH in-memory registration store seeded to match.

    The routes go through the store-first service now, so a fresh per-test store is
    monkeypatched over the module-level (reset-exempt) singleton to keep tests
    isolated; it is seeded from ``routes`` so the store-backed GET/DELETE see the
    same state the fake router is primed with.
    """
    from tai42_skeleton.app.build import _invalidate_policy_cache
    from tai42_skeleton.sub_mcp import service
    from tai42_skeleton.sub_mcp import store as sub_mcp_store

    from ..access_control.conftest import FakeRedis

    # A successful register/unregister bumps the policy version (so cached capability
    # projections re-read the new mount set) through the mount-change listener the
    # composition root wires; the bump goes through ``policy_version``'s Redis — point it at a
    # per-test FakeRedis so the bump is observable and never hits a backend.
    redis = FakeRedis(strings={}, hashes={})
    install_access_control_redis(monkeypatch, redis)
    monkeypatch.setattr(service, "_mount_change_listeners", [])
    service.on_mount_changed(_invalidate_policy_cache)

    def _install(routes=None, registered=("get_forecast",)):
        routes = routes or {}
        serve_tools(*registered)
        fake = _FakeRouter(dict(routes))
        bind_sub_mcp_router(fake)
        fresh_store = sub_mcp_store.InMemorySubMcpStore()
        for slug, config in routes.items():
            fresh_store._routes[slug] = config
        monkeypatch.setattr(sub_mcp_store, "_IN_MEMORY_STORE", fresh_store)
        monkeypatch.setattr(
            tai42_app,
            "_impl",
            SimpleNamespace(
                sub_app=SimpleNamespace(mcp_sub_app_router=fake),
                tools=_FakeTools(registered),
            ),
        )
        fake.store = fresh_store
        fake.redis = redis
        return fake

    return _install


# -- GET /api/sub-mcp --------------------------------------------------------


async def test_list_serializes_routes(install):
    install({"weather": RouteConfig(tools=["get_forecast"], transport="http")})
    resp = await router.list_sub_mcp(path_params_request())
    assert resp.status_code == 200
    # Each entry carries the served mount: the URL the app is served at, the access pattern
    # mapping every sub-path of it and the URL a client connects to, so a client never rebuilds any.
    assert response_json(resp) == {
        "data": {
            "weather": {
                "tools": ["get_forecast"],
                "transport": "http",
                "mount_url": "/app/weather",
                "endpoint_url": "/app/weather",
                "access_pattern": r"^/app/weather/.*$",
            }
        }
    }


async def test_list_is_ordered_by_slug(install):
    install({slug: RouteConfig(tools=["get_forecast"], transport="http") for slug in ("relay", "alerts", "events")})
    resp = await router.list_sub_mcp(path_params_request())
    assert list(response_json(resp)["data"]) == ["alerts", "events", "relay"]


async def test_list_empty(install):
    install({})
    resp = await router.list_sub_mcp(path_params_request())
    assert response_json(resp) == {"data": {}}


# -- POST /api/sub-mcp -------------------------------------------------------


async def test_register_happy(install):
    fake = install({})
    resp = await router.register_sub_mcp(_body_req(b'{"slug": "weather", "tools": ["get_forecast"]}'))
    assert resp.status_code == 200
    assert response_json(resp) == {"data": {"slug": "weather", "tools": ["get_forecast"], "transport": "http"}}
    assert fake.registered == [("weather", ["get_forecast"], "http")]
    # The registration is durable: it persisted to the store, not just the router.
    stored = await fake.store.get_route("weather")
    assert stored is not None
    assert stored.tools == ["get_forecast"]


async def test_register_with_transport(install):
    fake = install({}, registered=("get_forecast",))
    resp = await router.register_sub_mcp(
        _body_req(b'{"slug": "weather", "tools": ["get_forecast"], "transport": "sse"}')
    )
    assert resp.status_code == 200
    assert response_data(resp)["transport"] == "sse"
    assert fake.registered == [("weather", ["get_forecast"], "sse")]


async def test_registering_again_without_a_transport_keeps_the_stored_one(install):
    fake = install({"weather": RouteConfig(tools=[], transport="sse")})
    resp = await router.register_sub_mcp(_body_req(b'{"slug": "weather", "tools": ["get_forecast"]}'))
    assert resp.status_code == 200
    assert response_data(resp) == {"slug": "weather", "tools": ["get_forecast"], "transport": "sse"}
    assert fake.registered == [("weather", ["get_forecast"], "sse")]
    assert await fake.store.get_route("weather") == RouteConfig(tools=["get_forecast"], transport="sse")


async def test_registering_again_with_a_transport_swaps_it(install):
    fake = install({"weather": RouteConfig(tools=["get_forecast"], transport="sse")})
    resp = await router.register_sub_mcp(
        _body_req(b'{"slug": "weather", "tools": ["get_forecast"], "transport": "http"}')
    )
    assert response_data(resp)["transport"] == "http"
    assert fake.registered == [("weather", ["get_forecast"], "http")]


async def test_the_operation_keeps_the_stored_transport_when_none_is_named(install):
    # The projected MCP tool runs the operation directly, with no HTTP extractor in front.
    from tai42_skeleton.operations.sub_mcp import register_sub_mcp

    install({"weather": RouteConfig(tools=[], transport="sse")})
    assert (await register_sub_mcp(slug="weather", tools=["get_forecast"]))["transport"] == "sse"


@pytest.mark.parametrize("transport", ["carrier-pigeon", "stdio"])
async def test_register_a_transport_that_serves_nothing_over_http_400(install, transport):
    fake = install({})
    body = {"slug": "weather", "tools": ["get_forecast"], "transport": transport}
    resp = await router.register_sub_mcp(_body_req(json.dumps(body).encode()))
    assert resp.status_code == 400
    assert response_error(resp) == (
        f"transport {transport!r} of sub-MCP app 'weather' must be one of ('http', 'sse'), "
        "the transports that serve over HTTP"
    )
    assert fake.store._routes == {}


async def test_register_sse_on_a_server_with_several_workers_400(install, monkeypatch):
    fake = install({})
    monkeypatch.setenv(SERVE_WORKERS_VAR, "2")
    resp = await router.register_sub_mcp(
        _body_req(b'{"slug": "weather", "tools": ["get_forecast"], "transport": "sse"}')
    )
    assert resp.status_code == 400
    assert "not supported on a server with 2 workers" in response_error(resp)
    assert fake.store._routes == {}


async def test_register_bad_slug_400(install):
    # A slug with a '/' would register a route the dispatcher can never reach or
    # delete (a permanent phantom) — rejected up front.
    install({})
    resp = await router.register_sub_mcp(_body_req(b'{"slug": "a/b", "tools": ["get_forecast"]}'))
    assert resp.status_code == 400
    assert "slug" in response_error(resp)


async def test_register_slug_with_trailing_newline_400(install):
    # ``\Z`` (not ``$``) anchors the slug so a trailing newline cannot slip through
    # and mint a phantom, unreachable route.
    install({})
    resp = await router.register_sub_mcp(_body_req(b'{"slug": "weather\\n", "tools": ["get_forecast"]}'))
    assert resp.status_code == 400
    assert "slug" in response_error(resp)


async def test_register_unknown_tools_400_names_every_miss(install):
    fake = install({}, registered=("get_forecast",))
    resp = await router.register_sub_mcp(
        _body_req(b'{"slug": "weather", "tools": ["get_forecast", "ghost", "phantom"]}')
    )
    assert resp.status_code == 400
    assert response_error(resp) == (
        "served tool 'ghost' is not a registered tool\nserved tool 'phantom' is not a registered tool"
    )
    assert fake.store._routes == {}


async def test_register_missing_slug_400(install):
    install({})
    resp = await router.register_sub_mcp(_body_req(b'{"tools": ["x"]}'))
    assert resp.status_code == 400
    assert "slug" in response_error(resp)


async def test_register_missing_tools_400(install):
    install({})
    resp = await router.register_sub_mcp(_body_req(b'{"slug": "weather"}'))
    assert resp.status_code == 400
    assert "tools" in response_error(resp)


async def test_register_non_string_tools_400(install):
    install({})
    resp = await router.register_sub_mcp(_body_req(b'{"slug": "weather", "tools": [1, 2]}'))
    assert resp.status_code == 400


async def test_register_bad_json_400(install):
    install({})
    resp = await router.register_sub_mcp(_body_req(b"nope"))
    assert resp.status_code == 400
    assert "invalid JSON" in response_error(resp)


async def test_register_non_object_body_400(install):
    # Valid JSON but not an object (e.g. a list) is rejected before any registration.
    install({})
    resp = await router.register_sub_mcp(_body_req(b"[1, 2]"))
    assert resp.status_code == 400
    assert "JSON object" in response_error(resp)


# -- DELETE /api/sub-mcp/{slug} ----------------------------------------------


async def test_unregister_happy(install):
    fake = install({"weather": RouteConfig(tools=["get_forecast"])})
    resp = await router.unregister_sub_mcp(path_params_request(slug="weather"))
    assert resp.status_code == 200
    assert response_json(resp) == {"data": {"slug": "weather", "removed": True}}
    assert fake.unregistered == ["weather"]
    # Removed from the durable store, not just the local router.
    assert await fake.store.get_route("weather") is None


async def test_unregister_store_only_slug_succeeds(install):
    # A slug registered on a SIBLING worker is present in the shared store but not
    # bound in this worker's router. It must still be deletable from here.
    fake = install({})
    await fake.store.save_route("remote", RouteConfig(tools=["get_forecast"]))
    resp = await router.unregister_sub_mcp(path_params_request(slug="remote"))
    assert resp.status_code == 200
    assert response_json(resp) == {"data": {"slug": "remote", "removed": True}}
    # It was store-only, so nothing was torn down locally, but the store row is gone.
    assert fake.unregistered == []
    assert await fake.store.get_route("remote") is None


async def test_list_reads_store_not_local_cache(install):
    # A slug registered on a SIBLING worker lives in the shared store but is not
    # bound in this worker's router. GET must read the durable store so the list is
    # coherent across workers — the sibling's route shows up here even though the
    # local router never saw it.
    fake = install({})
    await fake.store.save_route("remote", RouteConfig(tools=["get_forecast"], transport="sse"))
    resp = await router.list_sub_mcp(path_params_request())
    assert resp.status_code == 200
    assert response_json(resp) == {
        "data": {
            "remote": {
                "tools": ["get_forecast"],
                "transport": "sse",
                "mount_url": "/app/remote",
                "endpoint_url": "/app/remote/sse",
                "access_pattern": r"^/app/remote/.*$",
            }
        }
    }
    # It is store-only — the local router cache never bound it.
    assert "remote" not in fake.routes


async def test_unregister_unknown_404(install):
    fake = install({})
    resp = await router.unregister_sub_mcp(path_params_request(slug="ghost"))
    assert resp.status_code == 404
    assert "not found" in response_error(resp)
    assert fake.unregistered == []


# -- policy-version bump on mount mutation (projection invalidation) ----------


async def test_register_and_unregister_bump_policy_version(install, monkeypatch):
    # A mount is a reachable surface, so registering or unregistering one must invalidate
    # cached capability projections exactly as a route-table edit does — by bumping the
    # policy version, which access control on does.
    set_access_control(monkeypatch, enable=True)
    from tai42_skeleton.access_control.settings import access_control_settings

    version_key = access_control_settings().policy_version_key
    fake = install({})

    v0 = int(fake.redis._strings.get(version_key, 0))
    resp = await router.register_sub_mcp(_body_req(b'{"slug": "weather", "tools": ["get_forecast"]}'))
    assert resp.status_code == 200
    v1 = int(fake.redis._strings[version_key])
    assert v1 == v0 + 1

    resp = await router.unregister_sub_mcp(path_params_request(slug="weather"))
    assert resp.status_code == 200
    v2 = int(fake.redis._strings[version_key])
    assert v2 == v1 + 1


async def test_failed_register_and_unregister_do_not_bump_version(install):
    # A registration/unregistration that wrote nothing (an unknown tool 400, an unknown
    # slug 404) must NOT bump the version — no surface changed.
    from tai42_skeleton.access_control.settings import access_control_settings

    version_key = access_control_settings().policy_version_key
    fake = install({}, registered=("get_forecast",))

    resp = await router.register_sub_mcp(_body_req(b'{"slug": "weather", "tools": ["ghost"]}'))
    assert resp.status_code == 400
    assert version_key not in fake.redis._strings

    resp = await router.unregister_sub_mcp(path_params_request(slug="ghost"))
    assert resp.status_code == 404
    assert version_key not in fake.redis._strings


def _gate_off_without_gate_redis(monkeypatch) -> None:
    """Access control off, and no Redis for the gate: neither its own URL nor the default."""
    from tai42_kit.clients import client_ctx
    from tai42_kit.settings import reset_all_settings

    from tai42_skeleton.access_control import api_key_lifecycle, policy_version

    monkeypatch.setenv("ACCESS_CONTROL_ENABLE", "false")
    monkeypatch.delenv("ACCESS_CONTROL_REDIS_URL", raising=False)
    monkeypatch.delenv("TAI_DEFAULT_REDIS_URL", raising=False)
    # The real client factory, so a bump that reached for the gate's Redis would raise.
    monkeypatch.setattr(api_key_lifecycle, "client_ctx", client_ctx)
    monkeypatch.setattr(policy_version, "client_ctx", client_ctx)
    reset_all_settings()


async def test_register_and_unregister_with_the_gate_off_need_no_gate_redis(install, monkeypatch):
    # With access control off nothing reads the policy version, so a mount change bumps
    # nothing and the gate's Redis is never needed: both doors answer 200.
    fake = install({})
    _gate_off_without_gate_redis(monkeypatch)

    resp = await router.register_sub_mcp(_body_req(b'{"slug": "weather", "tools": ["get_forecast"]}'))
    assert resp.status_code == 200, response_json(resp)
    assert fake.registered == [("weather", ["get_forecast"], "http")]

    resp = await router.unregister_sub_mcp(path_params_request(slug="weather"))
    assert resp.status_code == 200, response_json(resp)
    assert fake.unregistered == ["weather"]


@pytest.mark.parametrize(
    ("slug", "transport", "named"),
    [("a/b", "http", "slug"), ("weather\n", "http", "slug"), ("weather", "carrier-pigeon", "transport")],
)
async def test_the_operation_refuses_a_bad_slug_or_transport_for_every_door(install, slug, transport, named):
    # The projected MCP tool runs the operation directly, with no HTTP extractor in front:
    # the core's rule refuses it with the same typed 400.
    from tai42_skeleton.operations.errors import BadRequestError
    from tai42_skeleton.operations.sub_mcp import register_sub_mcp

    with pytest.raises(BadRequestError, match=named) as excinfo:
        await register_sub_mcp(slug=slug, tools=["get_forecast"], transport=transport)
    assert excinfo.value.status == 400
