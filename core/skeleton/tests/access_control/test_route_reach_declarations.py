"""Routes declare their reach and every access-control reader takes it from the declaration.

``self_service`` (a caller self-service surface the seeded editor/viewer ceilings admit),
``any_authenticated`` (reachable by any authenticated identity whatever the route table maps)
and ``pre_auth`` (a public pre-authentication surface whose presented credential is never
verified). The settings carry no route knowledge: with their prefix and pattern defaults
empty, the login doors, the asset door and the identity-introspection route keep their
reach from the declarations alone. A made-up plugin's route modules (not any real router),
imported under their mount bindings as the plugin loader imports them, prove a plugin's
declarations are read exactly like the platform's own.
"""

from __future__ import annotations

import copy
import importlib
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from types import ModuleType

import pytest
from fastmcp.server.auth import AccessToken
from starlette.applications import Starlette
from starlette.authentication import AuthCredentials
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from starlette.testclient import TestClient
from starlette.types import Message, Receive, Scope, Send
from tai42_contract.access_control import KEY_FINGERPRINT_CLAIM
from tai42_contract.app import tai42_app
from tests._route_generations import ProbeRoute, commit_generation

from tai42_skeleton.access_control import role_gate
from tai42_skeleton.access_control import verifier as verifier_module
from tai42_skeleton.access_control.adapter import AuthAdapter
from tai42_skeleton.access_control.backend import AccessControlAuthBackend, AuthorizationError
from tai42_skeleton.access_control.middleware import ResourceGuardMiddleware
from tai42_skeleton.access_control.path_canon import MalformedPathError
from tai42_skeleton.access_control.policy import policy_enforcer
from tai42_skeleton.access_control.projection import _build_admits
from tai42_skeleton.access_control.role_surface import EDITOR_JQ, VIEWER_JQ
from tai42_skeleton.access_control.settings import AccessControlSettings, access_control_settings
from tai42_skeleton.access_control.standing import live_contexts, resolve_standing
from tai42_skeleton.access_control.user import TaiUser
from tai42_skeleton.access_control.verifier import AccessControlVerifier
from tai42_skeleton.app.mount_map import bind_module
from tai42_skeleton.app.route_registry.registry import route_registry
from tai42_skeleton.app.route_registry.scan import _SpecApp, load_api_routes
from tai42_skeleton.authz import check
from tai42_skeleton.authz.condition_view import bound_conditions_view
from tai42_skeleton.authz.identity import CallerIdentity
from tai42_skeleton.operations import OperationRegistry, operation
from tai42_skeleton.operations.decorator import operation_metadata_of
from tai42_skeleton.operations.errors import PermissionDeniedError

from ..app._fixtures import synthetic_reach_plugin
from ._auth_backend import TokenTableVerifier, auth_backend, authenticate_and_decide, http_connection
from .conftest import FakeAccessControlPg, FakeRedis, install_access_control_stores


@pytest.fixture
def synthetic_routes() -> Iterator[ModuleType]:
    """Import the made-up plugin's route modules into the process registry, each under its
    item's mount binding; drop their rows afterwards."""
    routes_before = dict(route_registry._routes)
    generation_before = copy.deepcopy(route_registry._generation)
    module_names = [name for name, _binding in synthetic_reach_plugin.ROUTE_ITEMS]
    for name in module_names:
        sys.modules.pop(name, None)
    with tai42_app.bound(_SpecApp()):
        for name, binding in synthetic_reach_plugin.ROUTE_ITEMS:
            with bind_module(binding):
                importlib.import_module(name)
    role_gate.reset_route_index()
    verifier_module.reset_registered_reserved_paths()
    try:
        yield synthetic_reach_plugin
    finally:
        for name in module_names:
            sys.modules.pop(name, None)
        route_registry._routes = routes_before
        route_registry._generation = generation_before
        role_gate.reset_route_index()
        verifier_module.reset_registered_reserved_paths()


async def _ok(_request: Request) -> Response:
    return JSONResponse({"data": {}})


def _by_pair() -> dict[tuple[str, str], object]:
    return {(method, meta.path): meta for meta in load_api_routes() for method in meta.methods}


# -- the platform's own declarations ------------------------------------------------


def test_platform_login_doors_declare_pre_auth() -> None:
    by_pair = _by_pair()
    for pair in (("GET", "/api/login/methods"), ("POST", "/api/login/claim")):
        meta = by_pair[pair]
        assert meta.pre_auth is True, pair  # type: ignore[attr-defined]
        assert meta.public is True, pair  # type: ignore[attr-defined]


@pytest.mark.parametrize("path", ["/api/auth/me", "/api/me/limits", "/api/doors"])
def test_a_route_any_authenticated_identity_reaches_declares_so(path: str) -> None:
    meta = _by_pair()[("GET", path)]
    assert meta.any_authenticated is True  # type: ignore[attr-defined]
    assert meta.authed is True  # type: ignore[attr-defined]


def test_platform_self_service_declarations() -> None:
    # The platform's own caller self-service surfaces under the control plane: every own-key
    # route of the api-keys subtree, the tokens payload, the mint capabilities, the identity
    # projection, claim-link creation, the read-only scopes listing, logout, the caller's own
    # per-person limits, the listing of what the caller owns, the door registry the nav is built from, and the
    # media formats with the conversions, the caller's own list of them and the lines of the caller's places.
    declared = {
        (method, meta.path)
        for meta in load_api_routes()
        if meta.self_service and meta.owner.kind == "core"
        for method in meta.methods
    }
    assert declared == {
        ("GET", "/api/auth/scopes"),
        ("GET", "/api/auth/tokens-payload"),
        ("POST", "/api/auth/api-keys"),
        ("PUT", "/api/auth/api-keys/{user_id}"),
        ("DELETE", "/api/auth/api-keys/{user_id}"),
        ("POST", "/api/auth/claim-links"),
        ("GET", "/api/auth/capabilities"),
        ("GET", "/api/auth/me"),
        ("GET", "/api/auth/api-keys/{user_id}/policy/versions"),
        ("POST", "/api/auth/api-keys/{user_id}/policy/rollback"),
        ("POST", "/api/auth/api-keys/{user_id}/scopes"),
        ("POST", "/api/auth/logout"),
        ("GET", "/api/me/limits"),
        ("GET", "/api/ownership/my-things"),
        ("GET", "/api/doors"),
        ("GET", "/api/media-formats"),
        ("GET", "/api/media-formats/conversions"),
        ("POST", "/api/media-formats/my-conversions"),
        ("PUT", "/api/media-formats/my-conversions/{from_format}/{to_format}/default"),
        ("DELETE", "/api/media-formats/my-conversions/{from_format}/{to_format}/{tool}"),
        ("GET", "/api/media-formats/places"),
        ("PUT", "/api/media-formats/places/{kind}/{name}"),
    }


# -- a plugin's declarations are read like the platform's ---------------------------


def test_synthetic_plugin_routes_record_their_reach(synthetic_routes: ModuleType) -> None:
    assert route_registry.match("/api/auth/synthetic/one", "GET").self_service is True  # type: ignore[union-attr]
    assert route_registry.match("/api/auth/synthetic/one", "PUT").self_service is True  # type: ignore[union-attr]
    identity = route_registry.match(synthetic_routes.ANY_AUTHENTICATED_PATH, "GET")
    assert identity is not None
    assert identity.any_authenticated is True
    entry = route_registry.match(synthetic_routes.PRE_AUTH_PATH, "POST")
    assert entry is not None
    assert (entry.pre_auth, entry.public) == (True, True)
    # Every route is recorded as the plugin's own, never as a core route.
    self_service = route_registry.match("/api/auth/synthetic/one", "GET")
    assert self_service is not None
    assert {meta.owner.kind for meta in (self_service, identity, entry)} == {"plugin"}


# -- a self-service route is admitted from its declaration at every door -------------

_OWN_PATH = "/api/auth/widgets/me/rotate"
_OWN_ROUTE = ProbeRoute(_OWN_PATH, methods=("PUT",), action="write", self_service=True)


@dataclass(frozen=True)
class _Doors:
    """The three doors that decide a condition, each answering whether it admits a caller's request.

    ``ed`` and ``vw`` hold the editor and viewer roles; ``ed-ceiling`` and ``vw-ceiling`` carry the
    role's ceiling with no role pointer, so no level governs them and a refusal is the ceiling's own.
    """

    backend: AccessControlAuthBackend

    async def gate(self, caller: str, method: str, path: str) -> bool:
        conn = http_connection({"Authorization": f"Bearer {caller}"}, path=path, method=method)
        try:
            await authenticate_and_decide(self.backend, conn)
        except AuthorizationError:
            return False
        return True

    async def projection(self, caller: str, method: str, path: str) -> bool:
        enforcer = policy_enforcer(access_control_settings())
        version = await enforcer.current_policy_version()
        standing = await resolve_standing(enforcer, caller, version=version, verified_claims={})
        contexts = await live_contexts(enforcer, standing)
        admits = await _build_admits(enforcer, standing, standing.effective_scopes, {}, contexts, caller, version)
        async with bound_conditions_view(standing):
            return await admits(path, method)

    async def tool(self, caller: str, method: str, template: str, arguments: dict[str, object]) -> bool:
        @operation(name="own_item", summary="Own item", tags=["synthetic"], registry=OperationRegistry())
        async def own_item(**_: object) -> dict[str, object]:
            return {}

        target = operation_metadata_of(own_item)
        target.route_template, target.http_method = template, method
        try:
            await check(CallerIdentity(user_id=caller, effective_scopes=("*",)), target, arguments)
        except PermissionDeniedError:
            return False
        return True


@pytest.fixture
def doors(monkeypatch: pytest.MonkeyPatch, role_holders: FakeAccessControlPg, redis: FakeRedis) -> _Doors:
    role_holders.add_policy("ed-ceiling", scopes=["*"], condition={"content": EDITOR_JQ})
    role_holders.add_policy("vw-ceiling", scopes=["*"], condition={"content": VIEWER_JQ})
    install_access_control_stores(monkeypatch, role_holders, redis)
    callers = ("ed", "vw", "ed-ceiling", "vw-ceiling")
    return _Doors(auth_backend(TokenTableVerifier({caller: caller for caller in callers})))


@pytest.mark.parametrize("caller", ["ed", "vw", "ed-ceiling", "vw-ceiling"])
async def test_a_plugin_self_service_route_is_admitted_at_every_door_on_the_methods_it_serves(
    synthetic_routes: ModuleType, doors: _Doors, caller: str
) -> None:
    path, template = "/api/auth/synthetic/one", synthetic_routes.SELF_SERVICE_TEMPLATE
    for method in ("GET", "HEAD", "PUT"):
        assert await doors.gate(caller, method, path) is True, method
        assert await doors.projection(caller, method, path) is True, method
        assert await doors.tool(caller, method, template, {"item": "one"}) is True, method
    # A method the route does not serve, and a path past its one bound segment, are not the route.
    for method, other in (("POST", path), ("GET", f"{path}/extra")):
        assert await doors.gate(caller, method, other) is False, (method, other)
        assert await doors.projection(caller, method, other) is False, (method, other)
    assert await doors.tool(caller, "POST", template, {"item": "one"}) is False


@pytest.mark.parametrize("caller", ["ed", "vw", "ed-ceiling", "vw-ceiling"])
async def test_a_control_plane_route_declaring_nothing_is_refused_at_every_door(doors: _Doors, caller: str) -> None:
    path = "/api/auth/scopes"
    route = role_gate.resolve_route_meta(path, "POST")
    assert route is not None
    assert route.self_service is False
    assert await doors.gate(caller, "POST", path) is False
    assert await doors.projection(caller, "POST", path) is False
    assert await doors.tool(caller, "POST", path, {}) is False


@pytest.mark.parametrize("path", ["/studio/settings", "/app/acme/mcp"])
async def test_a_path_with_no_handler_route_is_decided_by_the_ceiling_alone(doors: _Doors, path: str) -> None:
    assert role_gate.resolve_route_meta(path, "POST") is None
    for door in (doors.gate, doors.projection):
        assert await door("ed", "POST", path) is True
        assert await door("vw", "POST", path) is False
        assert await door("vw", "GET", path) is True


async def test_a_request_whose_route_cannot_be_resolved_is_denied(synthetic_routes: ModuleType, doors: _Doors) -> None:
    # An encoded slash in a one-segment parameter fails the resolution itself.
    path = "/api/auth/synthetic/one%2Ftwo"
    with pytest.raises(MalformedPathError):
        role_gate.resolve_route_meta(path, "GET")
    assert await doors.gate("ed", "GET", path) is False


@pytest.mark.parametrize("caller", ["ed", "vw"])
async def test_a_self_service_route_committed_later_opens_at_once_and_closes_with_its_generation(
    route_registry_restored: None, doors: _Doors, role_holders: FakeAccessControlPg, redis: FakeRedis, caller: str
) -> None:
    policy, version = copy.deepcopy(role_holders.policy_body(caller)), redis.policy_version()
    commit_generation(route_registry)
    assert await doors.gate(caller, "PUT", _OWN_PATH) is False

    commit_generation(route_registry, _OWN_ROUTE)
    assert await doors.gate(caller, "PUT", _OWN_PATH) is True
    assert await doors.projection(caller, "PUT", _OWN_PATH) is True
    assert await doors.tool(caller, "PUT", _OWN_PATH, {}) is True

    commit_generation(route_registry)
    assert await doors.gate(caller, "PUT", _OWN_PATH) is False
    assert await doors.projection(caller, "PUT", _OWN_PATH) is False
    assert await doors.tool(caller, "PUT", _OWN_PATH, {}) is False
    assert role_holders.policy_body(caller) == policy
    assert redis.policy_version() == version


# -- the guard reads a plugin's any-authenticated declaration ------------------------


def _scoped_key_scope(path: str) -> dict:
    """An authenticated HTTP request from a scoped key holding ``reports`` and no ``*``."""
    user = TaiUser(AccessToken(token="t", client_id="scoped-key", scopes=["reports"], claims={}))
    return {
        "type": "http",
        "method": "GET",
        "path": path,
        "raw_path": path.encode("ascii"),
        "root_path": "",
        "query_string": b"",
        "headers": [],
        "user": user,
        "auth": AuthCredentials(["reports"]),
    }


async def _asgi_ok(_scope: Scope, _receive: Receive, send: Send) -> None:
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok"})


async def _guard_status(monkeypatch, path: str) -> int:
    """The status the resource guard answers ``path`` with, over the real verifier and no route rows.

    The scoped key's own policy is stored, so the guard's per-request identity rebuild finds it.
    """
    settings = AccessControlSettings()
    pg = FakeAccessControlPg()
    pg.add_policy("scoped-key", scopes=["reports"], policy_data={KEY_FINGERPRINT_CLAIM: "fp-scoped-key"})
    install_access_control_stores(monkeypatch, pg, FakeRedis())
    guard = ResourceGuardMiddleware(
        _asgi_ok, AccessControlVerifier(settings, providers=[]), settings.public_resource_id
    )
    sent: list[Message] = []

    async def receive() -> Message:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: Message) -> None:
        sent.append(message)

    await guard(_scoped_key_scope(path), receive, send)
    return next(message["status"] for message in sent if message["type"] == "http.response.start")


async def test_a_scoped_key_reaches_a_plugin_any_authenticated_route(synthetic_routes: ModuleType, monkeypatch) -> None:
    # The authenticated route resolves to the universal scope the key does not hold, yet its
    # ``any_authenticated`` declaration admits every authenticated identity.
    assert await _guard_status(monkeypatch, synthetic_routes.ANY_AUTHENTICATED_PATH) == 200


async def test_a_scoped_key_is_refused_a_plugin_route_without_the_declaration(
    synthetic_routes: ModuleType, monkeypatch
) -> None:
    # The same key on the plugin's authenticated route that declares no ``any_authenticated``:
    # the universal scope it resolves to is not held, so the guard refuses it.
    assert await _guard_status(monkeypatch, "/api/auth/synthetic/one") == 403


# -- the login surface: a stale credential never locks a caller out ----------------


def _login_client(settings: AccessControlSettings, *paths: tuple[str, str]) -> TestClient:
    routes = [Route(path, _ok, methods=[method]) for method, path in paths]
    return TestClient(Starlette(routes=routes, middleware=AuthAdapter(settings).get_middleware()))


def test_login_door_ignores_a_stale_bearer_with_the_defaults_empty() -> None:
    settings = AccessControlSettings()
    assert settings.always_public_path_prefixes == ()
    client = _login_client(settings, ("GET", "/api/login/methods"), ("POST", "/api/login/claim"))
    assert client.get("/api/login/methods", headers={"Authorization": "Bearer sk-stale"}).status_code == 200
    assert client.post("/api/login/claim", headers={"X-Api-Key": "tai-sess-stale"}).status_code == 200


def test_a_plugin_pre_auth_door_ignores_a_stale_bearer(synthetic_routes: ModuleType) -> None:
    client = _login_client(AccessControlSettings(), ("POST", synthetic_routes.PRE_AUTH_PATH))
    resp = client.post(synthetic_routes.PRE_AUTH_PATH, headers={"Authorization": "Bearer sk-stale"})
    assert resp.status_code == 200


def test_a_public_route_without_pre_auth_still_verifies_a_presented_credential(bound_app: object) -> None:
    # Publicness alone never skips verification: a public route keeps the caller's optional
    # identity, so a stale credential presented on it is a loud 401.
    client = _login_client(AccessControlSettings(), ("GET", "/health"))
    assert client.get("/health").status_code == 200
    assert client.get("/health", headers={"Authorization": "Bearer sk-stale"}).status_code == 401


def test_an_operator_prefix_still_feeds_the_pre_auth_skip() -> None:
    settings = AccessControlSettings(always_public_path_prefixes=("/operator-login",))
    client = _login_client(settings, ("GET", "/operator-login/form"))
    assert client.get("/operator-login/form", headers={"Authorization": "Bearer sk-stale"}).status_code == 200


# -- the asset door: public by its declaration, served methods only ----------------


@pytest.mark.parametrize("method", ["GET", "HEAD"])
async def test_asset_door_is_public_with_the_defaults_empty(monkeypatch, method: str) -> None:
    settings = AccessControlSettings()
    assert settings.always_public_route_patterns == ()
    install_access_control_stores(monkeypatch, FakeAccessControlPg(), FakeRedis())
    verifier = AccessControlVerifier(settings, providers=[])
    ids = await verifier.resolve_resource_ids("/api/plugins/acme-panel/studio/assets/index.js", method)
    assert ids == [settings.public_resource_id]


async def test_asset_door_unserved_method_falls_to_resolution(monkeypatch) -> None:
    settings = AccessControlSettings()
    install_access_control_stores(monkeypatch, FakeAccessControlPg(), FakeRedis())
    verifier = AccessControlVerifier(settings, providers=[])
    ids = await verifier.resolve_resource_ids("/api/plugins/acme-panel/studio/assets/index.js", "POST")
    assert settings.public_resource_id not in ids


# -- the control-plane prefix set comes from the mount records ---------------------


@pytest.fixture
def fresh_mount_registry(monkeypatch):
    from tai42_skeleton.app import raw_path_route, serving_core
    from tai42_skeleton.app.route_registry.registry import RouteRegistry

    registry = RouteRegistry()
    for module in (serving_core, verifier_module, raw_path_route):
        monkeypatch.setattr(module, "route_registry", registry)
    return registry


def test_control_plane_prefixes_are_api_alone_until_a_streamable_path_is_recorded(fresh_mount_registry) -> None:
    from tai42_skeleton.app import serving_core

    assert fresh_mount_registry.control_plane_prefixes() == ("/api",)
    # The SSE transport was never part of the control-plane pair.
    serving_core.record_sse_surface("/sse", "/messages")
    assert fresh_mount_registry.control_plane_prefixes() == ("/api",)
    serving_core.record_streamable_http_surface("/mcp", stateless=False)
    assert fresh_mount_registry.control_plane_prefixes() == ("/api", "/mcp")
    # A rebuilt epoch that mounts the transport elsewhere replaces the recorded path.
    serving_core.record_streamable_http_surface("/rpc/", stateless=True)
    assert fresh_mount_registry.control_plane_prefixes() == ("/api", "/rpc")


def test_spa_shell_follows_a_non_default_streamable_path(fresh_mount_registry) -> None:
    from tai42_skeleton.app import serving_core

    serving_core.record_streamable_http_surface("/rpc", stateless=False)
    verifier = AccessControlVerifier(AccessControlSettings(), providers=[])
    assert verifier._is_spa_shell_fallback("/rpc/x", "GET") is False
    assert verifier._is_spa_shell_fallback("/rpc", "GET") is False
    assert verifier._is_spa_shell_fallback("/mcp/x", "GET") is True
    assert verifier._is_spa_shell_fallback("/api/x", "GET") is False


def test_spa_catch_all_route_follows_a_non_default_streamable_path(fresh_mount_registry) -> None:
    from starlette.routing import Match

    from tai42_skeleton.app import serving_core
    from tai42_skeleton.app.raw_path_route import SpaFallbackRoute

    serving_core.record_streamable_http_surface("/rpc", stateless=False)
    route = SpaFallbackRoute("/{spa_path:path}", endpoint=_ok, methods=["GET"])

    def _match(path: str) -> Match:
        scope = {"type": "http", "method": "GET", "path": path, "root_path": ""}
        return route.matches(scope)[0]

    assert _match("/rpc/x") is Match.NONE
    assert _match("/api/x") is Match.NONE
    assert _match("/mcp/x") is Match.FULL
