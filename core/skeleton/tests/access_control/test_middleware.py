"""ASGI behavior of ``ResourceGuardMiddleware``: scope passthrough, the unknown
/ public / protected route decisions, scope checks, and the request-user context
set/reset around a successful downstream call.
"""

from __future__ import annotations

import logging
import re
from importlib import import_module

import pytest
from fastmcp.server.auth import AccessToken
from starlette.authentication import AuthCredentials, UnauthenticatedUser
from starlette.types import ASGIApp
from tai42_contract.access_control import KEY_FINGERPRINT_CLAIM
from tai42_contract.access_control.context import acting_identity, caller_may_read_secrets, get_current_user_id

from tai42_skeleton.access_control import middleware as middleware_module
from tai42_skeleton.access_control.middleware import DeploymentPrincipalMiddleware, ResourceGuardMiddleware
from tai42_skeleton.access_control.path_canon import canonicalize_path
from tai42_skeleton.access_control.policy import PolicyEnforcer, RenderedCondition
from tai42_skeleton.access_control.role_gate import resolve_route_meta
from tai42_skeleton.access_control.role_surface import EDITOR_JQ
from tai42_skeleton.access_control.settings import AccessControlSettings
from tai42_skeleton.access_control.user import TaiUser
from tai42_skeleton.access_control.verifier import AccessControlVerifier
from tai42_skeleton.authz.execution import execution_identity_scope
from tai42_skeleton.authz.execution_identity import get_execution_identity
from tai42_skeleton.authz.identity import DEPLOYMENT_IDENTITY
from tai42_skeleton.middleware.audit_log import AuditLogMiddleware

from .._audit_lines import AUDIT_REJECT_LINE, audit_lines, only_audit_line
from .._fakes.no_identity_provider import NoIdentityProvider
from .conftest import FakeAccessControlPg, FakeRedis, install_access_control_stores

PUBLIC_ID = "public"


class _FakeVerifier(AccessControlVerifier):
    """Subclasses the real verifier so it is accepted where one is expected;
    only ``resolve_resource_ids`` (the method the middleware calls) is faked."""

    def __init__(self, resource_ids: list[str]) -> None:
        self._ids = resource_ids

    async def resolve_resource_ids(
        self, path: str, method: str | None = None, *, policy_version: int | None = None
    ) -> list[str]:
        return self._ids


class _RaisingVerifier(AccessControlVerifier):
    """Stands in for a verifier whose backend fetch fails (fail-closed by raise)."""

    def __init__(self) -> None:
        pass

    async def resolve_resource_ids(
        self, path: str, method: str | None = None, *, policy_version: int | None = None
    ) -> list[str]:
        raise RuntimeError("redis down")


def _http_scope(path="/x", user=None, auth=None, method="GET", root_path="") -> dict:
    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "raw_path": path.encode("ascii"),
        "root_path": root_path,
        "query_string": b"",
        "headers": [],
    }
    if user is not None:
        scope["user"] = user
    if auth is not None:
        scope["auth"] = auth
    return scope


def _ws_scope(path="/x", user=None, auth=None) -> dict:
    scope = {
        "type": "websocket",
        "path": path,
        "query_string": b"",
        "headers": [],
    }
    if user is not None:
        scope["user"] = user
    if auth is not None:
        scope["auth"] = auth
    return scope


async def _drive(mw: ASGIApp, scope):
    sent: list[dict] = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    await mw(scope, receive, send)
    return sent


def _status(sent: list[dict]) -> int:
    return next(m["status"] for m in sent if m["type"] == "http.response.start")


def _body(sent: list[dict]) -> bytes:
    return next(m["body"] for m in sent if m["type"] == "http.response.body")


def _make_app(captured):
    async def app(scope, receive, send):
        captured["called"] = True
        captured["user_id_in_ctx"] = get_current_user_id()
        captured["secret_capable_in_ctx"] = caller_may_read_secrets()
        captured["identity_in_ctx"] = get_execution_identity()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    return app


def _authed_user(user_id="u1") -> TaiUser:
    return TaiUser(AccessToken(token="t", client_id=user_id, scopes=[], claims={}))


async def test_non_http_scope_passes_through():
    captured: dict = {}
    mw = ResourceGuardMiddleware(_make_app(captured), _FakeVerifier(["x"]), PUBLIC_ID)
    sent: list = []

    async def receive():
        return {}

    async def send(m):
        sent.append(m)

    await mw({"type": "lifespan"}, receive, send)
    assert captured.get("called") is True


DISABLE_HINT = "set ACCESS_CONTROL_ENABLE=false to disable access control for local development"


async def test_unknown_route_is_forbidden(caplog):
    mw = ResourceGuardMiddleware(_make_app({}), _FakeVerifier([]), PUBLIC_ID)
    with caplog.at_level("WARNING"):
        sent = await _drive(mw, _http_scope())
    assert _status(sent) == 403
    # The server-side log names the kill switch; the client body stays generic.
    assert DISABLE_HINT in caplog.text
    assert DISABLE_HINT.encode() not in _body(sent)


async def test_unknown_route_admits_super_admin():
    """A route with no configured resource fails closed for ordinary identities, but
    the admin discriminator is admitted — a root identity is never gated by a missing
    route row (it can map the route anyway)."""
    captured: dict = {}
    mw = ResourceGuardMiddleware(_make_app(captured), _FakeVerifier([]), PUBLIC_ID)
    admin = TaiUser(AccessToken(token="t", client_id="root", scopes=["*"], claims={}), is_admin=True)
    sent = await _drive(mw, _http_scope(user=admin, auth=AuthCredentials(["*"])))
    assert _status(sent) == 200
    assert captured["called"] is True
    assert captured["user_id_in_ctx"] == "root"


async def test_unknown_route_denies_non_admin_even_with_wildcard_scope():
    """A non-admin (here a wildcard-scoped but NOT admin-flagged identity — e.g. an owned
    key or a condition-bearing role-holder) still fails closed on an unconfigured route:
    the carve-out keys on the admin discriminator, never on the raw ``*`` scope."""
    mw = ResourceGuardMiddleware(_make_app({}), _FakeVerifier([]), PUBLIC_ID)
    non_admin = TaiUser(AccessToken(token="t", client_id="editor", scopes=["*"], claims={}), is_admin=False)
    sent = await _drive(mw, _http_scope(user=non_admin, auth=AuthCredentials(["*"])))
    assert _status(sent) == 403


async def test_public_route_allows_unauthenticated():
    captured: dict = {}
    mw = ResourceGuardMiddleware(_make_app(captured), _FakeVerifier([PUBLIC_ID]), PUBLIC_ID)
    scope = _http_scope(user=UnauthenticatedUser(), auth=AuthCredentials())
    sent = await _drive(mw, scope)
    assert captured["called"] is True
    assert _status(sent) == 200


async def test_route_matching_public_and_protected_is_treated_protected():
    # Deny wins: a path is public only when public is the ONLY resolved id. A
    # path that also matched a protected route must not be opened by an
    # over-broad public pattern — unauthenticated callers are challenged.
    mw = ResourceGuardMiddleware(_make_app({}), _FakeVerifier([PUBLIC_ID, "protected"]), PUBLIC_ID)
    scope = _http_scope(user=UnauthenticatedUser(), auth=AuthCredentials())
    sent = await _drive(mw, scope)
    assert _status(sent) == 401


async def test_protected_route_requires_authentication(caplog):
    mw = ResourceGuardMiddleware(_make_app({}), _FakeVerifier(["u1"]), PUBLIC_ID)
    scope = _http_scope(user=UnauthenticatedUser(), auth=AuthCredentials())
    with caplog.at_level("WARNING"):
        sent = await _drive(mw, scope)
    assert _status(sent) == 401
    assert DISABLE_HINT in caplog.text


async def test_protected_route_missing_scope_is_forbidden(caplog):
    mw = ResourceGuardMiddleware(_make_app({}), _FakeVerifier(["needed"]), PUBLIC_ID)
    scope = _http_scope(user=_authed_user(), auth=AuthCredentials(["other"]))
    with caplog.at_level("WARNING"):
        sent = await _drive(mw, scope)
    assert _status(sent) == 403
    # The client body is generic and does not disclose the required resource name.
    assert _body(sent) == b'{"error":"Forbidden"}'
    assert b"needed" not in _body(sent)
    # The required scope is logged server-side for operators.
    assert "needed" in caplog.text
    # The deny log also names the kill switch for local development.
    assert DISABLE_HINT in caplog.text


async def test_protected_route_with_matching_scope_runs_app_and_sets_context():
    captured: dict = {}
    mw = ResourceGuardMiddleware(_make_app(captured), _FakeVerifier(["res-a"]), PUBLIC_ID)
    scope = _http_scope(user=_authed_user("u7"), auth=AuthCredentials(["res-a"]))
    sent = await _drive(mw, scope)
    assert _status(sent) == 200
    assert captured["called"] is True
    assert captured["user_id_in_ctx"] == "u7"
    # Context is reset after the downstream call returns.
    assert get_current_user_id() is None


async def test_slashed_key_record_door_is_gated_like_a_plain_key_never_public(monkeypatch):
    """A NON-ADMIN scoped identity hitting a record door whose ``{key}`` carries ``/`` (sent
    as one ``%2F`` segment) is authorized/denied EXACTLY as with a plain key, and NEVER
    served as the public shell. The guard reasons on the canonical form of the RAW target,
    so the record family's protected resource resolves — the encoded slash never drops the
    key off the route into the public SPA catch-all."""
    from tai42_skeleton.access_control.role_gate import reset_route_index

    reset_route_index()
    pg = FakeAccessControlPg()
    # The record family maps to a protected resource on the canonical, one-segment form.
    pg.add_route(
        "/api/records-family",
        "records-res",
        pattern=r"^/api/states/[^/]+/records/[^/]+/[^/]+/[^/]+/[^/]+$",
    )
    mw = _real_guard(monkeypatch, pg)

    def _record_scope(key, *, user, auth):
        raw = f"/api/states/s/records/agent/a-42/thread/{key}"
        scope = _http_scope(path=raw.replace("%2F", "/"), user=user, auth=auth)
        scope["raw_path"] = raw.encode("ascii")
        return scope

    slashed = "bridge:web:acme.example.com%2Fu-42"
    plain = "plainkey"

    # (a) Unauthenticated: DENIED (401 — a protected route), NEVER the public shell (200).
    for key in (slashed, plain):
        sent = await _drive(mw, _record_scope(key, user=UnauthenticatedUser(), auth=AuthCredentials()))
        assert _status(sent) == 401, f"unauth {key} was not gated as protected: {_status(sent)}"

    # (b) Authenticated NON-ADMIN holding the resource scope: allowed, identically for both.
    for key in (slashed, plain):
        sent = await _drive(mw, _record_scope(key, user=_authed_user("editor"), auth=AuthCredentials(["records-res"])))
        assert _status(sent) == 200, f"scoped non-admin denied on {key}: {_status(sent)}"

    # (c) Authenticated NON-ADMIN WITHOUT the scope: denied 403, identically for both.
    for key in (slashed, plain):
        sent = await _drive(mw, _record_scope(key, user=_authed_user("editor"), auth=AuthCredentials(["other"])))
        assert _status(sent) == 403, f"scopeless non-admin not denied on {key}: {_status(sent)}"


@pytest.mark.usefixtures("access_control_off")
async def test_gate_off_middleware_binds_the_deployment_principal_mid_request_and_resets_after():
    """With access control disabled no ResourceGuard runs, so the gate-off entry binds the
    deployment principal — its caller id and its execution identity, which opens the
    secret-read capability — for a request on a ``caller`` route, and restores the defaults once it unwinds."""
    import_module("tai42_skeleton.routers.tools")  # registers the ``api:tools`` routes

    captured: dict = {}
    mw = DeploymentPrincipalMiddleware(_make_app(captured))
    sent = await _drive(mw, _http_scope("/api/tools"))
    assert _status(sent) == 200
    assert captured["user_id_in_ctx"] == "deployment"
    assert captured["identity_in_ctx"] is DEPLOYMENT_IDENTITY
    assert captured["secret_capable_in_ctx"] is True
    assert get_current_user_id() is None
    assert get_execution_identity() is None
    assert caller_may_read_secrets() is False


@pytest.mark.usefixtures("access_control_off")
async def test_gate_off_middleware_binds_nothing_on_a_public_door_route():
    """A ``public`` door binds no identity: with access control off its route runs with nothing bound."""
    import_module("tai42_skeleton.routers.health")  # registers the public ``health`` door's routes

    captured: dict = {}
    mw = DeploymentPrincipalMiddleware(_make_app(captured))
    sent = await _drive(mw, _http_scope("/health"))
    assert _status(sent) == 200
    assert captured["user_id_in_ctx"] is None
    assert captured["identity_in_ctx"] is None
    assert captured["secret_capable_in_ctx"] is False


@pytest.mark.usefixtures("access_control_off")
async def test_gate_off_middleware_binds_the_deployment_principal_where_no_served_route_covers_the_request():
    captured: dict = {}
    mw = DeploymentPrincipalMiddleware(_make_app(captured))
    sent = await _drive(mw, _http_scope("/no-route-here", method="DELETE"))
    assert _status(sent) == 200
    assert captured["user_id_in_ctx"] == "deployment"
    assert captured["identity_in_ctx"] is DEPLOYMENT_IDENTITY


@pytest.mark.usefixtures("access_control_off")
async def test_gate_off_middleware_resets_its_binds_when_downstream_raises():
    import_module("tai42_skeleton.routers.tools")  # registers the ``api:tools`` routes

    async def raising_app(scope, receive, send):
        raise RuntimeError("downstream boom")

    mw = DeploymentPrincipalMiddleware(raising_app)
    with pytest.raises(RuntimeError, match="downstream boom"):
        await _drive(mw, _http_scope("/api/tools"))
    assert get_current_user_id() is None
    assert get_execution_identity() is None
    assert caller_may_read_secrets() is False


async def test_gate_off_middleware_passes_non_http_scope_without_binding():
    seen: dict = {}

    async def probe(scope, receive, send):
        seen["called"] = True
        seen["secret_capable_in_ctx"] = caller_may_read_secrets()
        seen["identity_in_ctx"] = get_execution_identity()

    mw = DeploymentPrincipalMiddleware(probe)

    async def receive():
        return {}

    async def send(_m):
        pass

    await mw({"type": "lifespan"}, receive, send)
    assert seen["called"] is True
    # A non-http scope is untouched — nothing is bound for it.
    assert seen["secret_capable_in_ctx"] is False
    assert seen["identity_in_ctx"] is None


async def test_plugin_visible_read_sees_caller_mid_request_and_none_after():
    """A plugin reads the caller through the shared ``tai42_contract`` accessor, not
    a skeleton-internal one. Prove the guard writes the SAME context the contract
    exposes: an arbitrary downstream reader sees the caller mid-request and ``None``
    once the request unwinds."""
    from tai42_contract.access_control import get_current_user_id as contract_read

    seen: dict[str, str | None] = {}

    async def plugin_reader_app(scope, receive, send):
        # Stands in for any plugin resolving "who is calling right now".
        seen["mid_request"] = contract_read()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    mw = ResourceGuardMiddleware(plugin_reader_app, _FakeVerifier(["res-a"]), PUBLIC_ID)
    scope = _http_scope(user=_authed_user("plugin-caller"), auth=AuthCredentials(["res-a"]))
    sent = await _drive(mw, scope)
    assert _status(sent) == 200
    assert seen["mid_request"] == "plugin-caller"
    # The binding does not outlive the request.
    assert contract_read() is None


async def test_context_is_reset_when_downstream_raises():
    """The request-user context must be reset even when the downstream app raises,
    so a failed request never leaks an authenticated identity into the next one."""

    async def raising_app(scope, receive, send):
        raise RuntimeError("downstream boom")

    mw = ResourceGuardMiddleware(raising_app, _FakeVerifier(["res-a"]), PUBLIC_ID)
    scope = _http_scope(user=_authed_user("u9"), auth=AuthCredentials(["res-a"]))
    with pytest.raises(RuntimeError, match="downstream boom"):
        await _drive(mw, scope)
    # The finally-reset ran on the exception path.
    assert get_current_user_id() is None


async def test_wildcard_scope_grants_any_resource():
    captured: dict = {}
    mw = ResourceGuardMiddleware(_make_app(captured), _FakeVerifier(["res-a"]), PUBLIC_ID)
    scope = _http_scope(user=_authed_user(), auth=AuthCredentials(["*"]))
    sent = await _drive(mw, scope)
    assert _status(sent) == 200
    assert captured["called"] is True


async def test_multiple_protected_ids_require_all_scopes(caplog):
    # Deny wins: a path resolving to several protected resources (e.g. a broad
    # tier plus a more-specific override) requires the caller to hold EVERY one —
    # a broad tier's scope alone must not open the restricted route.
    mw = ResourceGuardMiddleware(_make_app({}), _FakeVerifier(["broad", "restricted"]), PUBLIC_ID)
    scope = _http_scope(user=_authed_user(), auth=AuthCredentials(["broad"]))
    with caplog.at_level("WARNING"):
        sent = await _drive(mw, scope)
    assert _status(sent) == 403


async def test_multiple_protected_ids_allow_when_all_scopes_held():
    captured: dict = {}
    mw = ResourceGuardMiddleware(_make_app(captured), _FakeVerifier(["broad", "restricted"]), PUBLIC_ID)
    scope = _http_scope(user=_authed_user(), auth=AuthCredentials(["broad", "restricted"]))
    sent = await _drive(mw, scope)
    assert _status(sent) == 200
    assert captured["called"] is True


async def test_resolve_error_fails_closed_with_403_on_http():
    """A verifier backend error must fail closed as a clean 403 deny, never leak
    out of the middleware as a raw 500."""
    mw = ResourceGuardMiddleware(_make_app({}), _RaisingVerifier(), PUBLIC_ID)
    sent = await _drive(mw, _http_scope())
    assert _status(sent) == 403


async def test_websocket_unknown_route_closes_with_policy_violation():
    """A deny on a websocket scope must send a websocket.close frame (1008), not
    an http.response.start (which would be a malformed close)."""
    mw = ResourceGuardMiddleware(_make_app({}), _FakeVerifier([]), PUBLIC_ID)
    sent = await _drive(mw, _ws_scope())
    assert sent == [{"type": "websocket.close", "code": 1008}]


async def test_websocket_protected_route_unauthenticated_closes():
    mw = ResourceGuardMiddleware(_make_app({}), _FakeVerifier(["u1"]), PUBLIC_ID)
    scope = _ws_scope(user=UnauthenticatedUser(), auth=AuthCredentials())
    sent = await _drive(mw, scope)
    assert sent == [{"type": "websocket.close", "code": 1008}]


async def test_public_and_protected_route_denies_unauthenticated_end_to_end(monkeypatch):
    # End-to-end through the REAL verifier: a path that is both a public exact
    # match and covered by a protected dynamic pattern resolves to both ids, so the
    # guard keeps it protected and challenges the unauthenticated request with 401.
    settings = AccessControlSettings()
    pg = FakeAccessControlPg()
    pg.add_route("/mixed", PUBLIC_ID)
    pg.add_route("/protected-template", "protected", pattern=r"^/mixed$")
    install_access_control_stores(monkeypatch, pg, FakeRedis())
    real_verifier = AccessControlVerifier(settings, providers=[NoIdentityProvider()])
    mw = ResourceGuardMiddleware(_make_app({}), real_verifier, PUBLIC_ID)
    scope = _http_scope(path="/mixed", user=UnauthenticatedUser(), auth=AuthCredentials())
    sent = await _drive(mw, scope)
    assert _status(sent) == 401


async def test_websocket_resolve_error_fails_closed_with_close():
    mw = ResourceGuardMiddleware(_make_app({}), _RaisingVerifier(), PUBLIC_ID)
    sent = await _drive(mw, _ws_scope())
    assert sent == [{"type": "websocket.close", "code": 1008}]


# -- any-authenticated reach: read from the route's declaration --------------------


class _SpyResolveVerifier(AccessControlVerifier):
    """Records every path it is asked to resolve, so a test can prove the any-authenticated
    reach is decided BEFORE (and without) route resolution."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def resolve_resource_ids(
        self, path: str, method: str | None = None, *, policy_version: int | None = None
    ) -> list[str]:
        self.calls.append(path)
        return []


async def test_any_authenticated_route_reaches_app_without_route_rows():
    # ``GET /api/auth/me`` declares ``any_authenticated=True``: an authenticated caller holding
    # no ``*`` reaches it with NO route rows, and the verifier's resolution is never consulted
    # (the store is never queried).
    captured: dict = {}
    spy = _SpyResolveVerifier()
    mw = ResourceGuardMiddleware(_make_app(captured), spy, PUBLIC_ID)
    scope = _http_scope(path="/api/auth/me", user=_authed_user("u1"), auth=AuthCredentials(["read"]))
    sent = await _drive(mw, scope)
    assert _status(sent) == 200
    assert captured["called"] is True
    # The identity contextvar is bound for the admitted request (the /me handler reads it).
    assert captured["user_id_in_ctx"] == "u1"
    assert spy.calls == []


async def test_any_authenticated_route_unauthenticated_is_401(caplog):
    mw = ResourceGuardMiddleware(_make_app({}), _FakeVerifier([]), PUBLIC_ID)
    scope = _http_scope(path="/api/auth/me", user=UnauthenticatedUser(), auth=AuthCredentials())
    with caplog.at_level("WARNING"):
        sent = await _drive(mw, scope)
    assert _status(sent) == 401
    assert DISABLE_HINT in caplog.text


async def test_any_authenticated_reach_is_the_declared_route_not_a_prefix():
    # A DIFFERENT unmapped /api/auth path still 403s (CASE A): the reach is the declaring
    # route's own, so it can never swallow a sibling route.
    mw = ResourceGuardMiddleware(_make_app({}), _FakeVerifier([]), PUBLIC_ID)
    scope = _http_scope(path="/api/auth/xyz", user=_authed_user(), auth=AuthCredentials(["*"]))
    sent = await _drive(mw, scope)
    assert _status(sent) == 403


@pytest.mark.usefixtures("empty_jq_library")
async def test_any_authenticated_reach_matches_the_jq_fence_on_the_canonical_path():
    # The declaration lookup and the backend's jq fence read ONE path — the canonical one —
    # so both spellings of the route are decided alike on both sides: the trailing-slash
    # ``/api/auth/me/`` is ``/api/auth/me``, admitted by the declaration AND by the editor
    # fence (the router then answers its own redirect).
    for spelling in ("/api/auth/me", "/api/auth/me/"):
        captured: dict = {}
        mw = ResourceGuardMiddleware(_make_app(captured), _FakeVerifier([]), PUBLIC_ID)
        scope = _http_scope(path=spelling, user=_authed_user(), auth=AuthCredentials(["read"]))
        assert _status(await _drive(mw, scope)) == 200, spelling
        assert captured["called"] is True

    # jq parity: the editor fence admits the canonical path every spelling reduces to.
    enforcer = PolicyEnforcer(AccessControlSettings())
    rendered = RenderedCondition(EDITOR_JQ, configured=True)
    canonical = canonicalize_path("/api/auth/me/")
    route = resolve_route_meta(canonical, "GET")
    assert route is not None
    request = {"path": canonical, "method": "GET", "self_service": route.self_service}
    await enforcer.enforce({"request": request}, rendered)


async def test_any_authenticated_reach_is_root_path_stripped():
    # Under a mount prefix the declaration lookup reasons on the canonical, ROOT-STRIPPED
    # path, exactly as the companion jq fence does: an authenticated caller to
    # ``/mnt/api/auth/me`` is the ``/api/auth/me`` route and reaches the app — a prefix-kept
    # lookup would miss it and fall through to resolution (here unmapped → 403).
    captured: dict = {}
    spy = _SpyResolveVerifier()
    mw = ResourceGuardMiddleware(_make_app(captured), spy, PUBLIC_ID)
    scope = _http_scope(
        path="/mnt/api/auth/me", user=_authed_user("u1"), auth=AuthCredentials(["read"]), root_path="/mnt"
    )
    sent = await _drive(mw, scope)
    assert _status(sent) == 200
    assert captured["called"] is True
    # Resolution is never consulted — the declaration decided it on the stripped path.
    assert spy.calls == []


async def test_a_method_the_route_does_not_serve_falls_to_resolution():
    # The reach is per served method: ``POST /api/auth/me`` resolves to no route, so it falls
    # to the normal resolution path and 403s as an unknown route.
    spy = _SpyResolveVerifier()
    mw = ResourceGuardMiddleware(_make_app({}), spy, PUBLIC_ID)
    scope = _http_scope(path="/api/auth/me", user=_authed_user(), auth=AuthCredentials(["*"]), method="POST")
    sent = await _drive(mw, scope)
    assert _status(sent) == 403
    assert spy.calls == ["/api/auth/me"]


# -- SPA-shell public fallback: terminal deny, public deep link, route walk ---


def _real_guard(monkeypatch, pg: FakeAccessControlPg, settings: AccessControlSettings | None = None):
    """A guard over the REAL verifier wired to fake stores — everything unmapped unless
    ``pg`` is seeded. Drives real classification (canonicalization, fallback, exclusions)."""
    settings = settings or AccessControlSettings()
    install_access_control_stores(monkeypatch, pg, FakeRedis())
    verifier = AccessControlVerifier(settings, providers=[NoIdentityProvider()])
    return ResourceGuardMiddleware(_make_app({}), verifier, PUBLIC_ID)


async def test_spa_deeplink_reaches_shell_unauthenticated(monkeypatch):
    # An unauthenticated GET to an inner Studio route resolves public (CASE B) and
    # reaches the app (the 200 shell), not 403 — the deep-link refresh fix.
    mw = _real_guard(monkeypatch, FakeAccessControlPg())
    sent = await _drive(mw, _http_scope(path="/agents", user=UnauthenticatedUser(), auth=AuthCredentials()))
    assert _status(sent) == 200


async def test_studio_asset_served_unauthenticated_despite_protected_row(monkeypatch):
    # End-to-end door repro: a studio-asset path that ALSO carries a protected route row
    # is served public (200) to an unauthenticated caller — the pattern tier resolves the
    # public id ALONE (CASE B), never {public, row-id} which deny-wins to 401. This is the
    # path an ESM-imported plugin bundle takes, unable to carry an auth header.
    pg = FakeAccessControlPg()
    pg.add_route("/api/plugins/x/studio/main-abc123.js", "plugins-scope")
    mw = _real_guard(monkeypatch, pg)
    sent = await _drive(
        mw,
        _http_scope(
            path="/api/plugins/x/studio/main-abc123.js",
            user=UnauthenticatedUser(),
            auth=AuthCredentials(),
        ),
    )
    assert _status(sent) == 200


async def test_webhook_post_reachable_unauthenticated(monkeypatch):
    # The public webhook ingress route is served (200) to an unauthenticated POST by its own
    # declaration — no route row. Its only lock is a topic verifier binding, not the gate.
    from tai42_skeleton.app.route_registry.scan import load_all_routes

    load_all_routes()  # the webhook route must be in the registry the declared-public tier reads
    mw = _real_guard(monkeypatch, FakeAccessControlPg())
    sent = await _drive(
        mw,
        _http_scope(
            path="/universal_webhook/events", user=UnauthenticatedUser(), auth=AuthCredentials(), method="POST"
        ),
    )
    assert _status(sent) == 200


async def test_unregistered_post_terminal_denies(monkeypatch, caplog):
    # An unauthenticated POST to a path the app does not serve resolves to nothing and
    # terminal-denies 403 with the route-unconfigured reason — never silently admitted.
    mw = _real_guard(monkeypatch, FakeAccessControlPg())
    with caplog.at_level(logging.INFO):
        sent = await _drive(
            mw,
            _http_scope(path="/not-registered", user=UnauthenticatedUser(), auth=AuthCredentials(), method="POST"),
        )
    assert _status(sent) == 403
    assert only_audit_line(caplog, AUDIT_REJECT_LINE).group("reason") == "route-unconfigured"


async def test_terminal_deny_unmatched_control_plane(monkeypatch, streamable_http_mounted):
    # An UNMATCHED path under a control-plane prefix (``/api`` and the mounted
    # streamable-http transport) terminal-denies (JSON 401/403), NEVER the shell.
    mw = _real_guard(monkeypatch, FakeAccessControlPg())
    for path in ("/api/does-not-exist", "/mcp/does-not-exist"):
        sent = await _drive(mw, _http_scope(path=path, user=UnauthenticatedUser(), auth=AuthCredentials()))
        assert _status(sent) in (401, 403)


@pytest.mark.parametrize(("with_a_row", "status"), [(False, 403), (True, 200)])
async def test_a_scoped_key_reaches_the_places_save_only_by_a_route_row(monkeypatch, bound_app, with_a_row, status):
    # The save admits its caller by the place's own kind, so the route's guard is what holds a key to its scopes.
    path = "/api/media-formats/places/widgets/own"
    pg = FakeAccessControlPg()
    pg.add_policy("scoped-key", scopes=["reports"], policy_data={KEY_FINGERPRINT_CLAIM: "fp-scoped-key"})
    if with_a_row:
        pg.add_route(path, "reports")
    user = TaiUser(AccessToken(token="t", client_id="scoped-key", scopes=["reports"], claims={}))
    sent = await _drive(
        _real_guard(monkeypatch, pg),
        _http_scope(path=path, user=user, auth=AuthCredentials(["reports"]), method="PUT"),
    )
    assert _status(sent) == status


async def test_websocket_deeplink_never_shell_public(monkeypatch):
    # A websocket upgrade carries no HTTP method → the GET-only fallback never fires →
    # the deep-link path is never shell-public; the connection is closed.
    mw = _real_guard(monkeypatch, FakeAccessControlPg())
    sent = await _drive(mw, _ws_scope(path="/agents", user=UnauthenticatedUser(), auth=AuthCredentials()))
    assert sent == [{"type": "websocket.close", "code": 1008}]


async def test_unauthenticated_route_walk(monkeypatch, bound_app):
    # Walk EVERY registered route + a hostile-path corpus with NO credentials.
    # Backstop invariant — the control plane never leaks unauthenticated, hostile
    # /api-canonicalizing forms never reach data, genuine deep links reach the shell.
    from tai42_skeleton.access_control.path_canon import under_prefix
    from tai42_skeleton.app.route_registry.scan import load_all_routes

    settings = AccessControlSettings()
    mw = _real_guard(monkeypatch, FakeAccessControlPg(), settings)

    def concretize(path: str) -> str:
        return re.sub(r"\{[^}]+\}", "probe", path)

    for meta in load_all_routes():
        # A mounted transport serves behind its own credential gate, not as a handler door;
        # it is covered by the declared-protection/mount tier, not this public-surface walk.
        if meta.mounted:
            continue
        # Walk EVERY declared method of every route, not GET alone: a public POST ingress
        # route must be served public, and an authed non-/api non-GET route must deny (the
        # GET-only shell fallback can never reach it).
        for method in meta.methods:
            path = concretize(meta.path)
            sent = await _drive(
                mw, _http_scope(path=path, user=UnauthenticatedUser(), auth=AuthCredentials(), method=method)
            )
            status = _status(sent)
            if meta.public:
                # A DECLARED-PUBLIC route is served public by design, whatever its path shape or
                # method: the login doors, the interactions callback and served-media /api
                # routes, the plugin studio-asset door, the readiness probes, and the
                # webhook/trigger ingress routes all register ``authed=False``, and the
                # verifier's owner-agnostic declared-public tier grants them the public id by
                # that declaration. Carving these out is NOT a weakening — the deny
                # invariant below still holds for every NON-public route.
                assert status == 200, f"declared-public route {method} {path} not served public: {status}"
            elif under_prefix(path, "/api") or under_prefix(path, "/mcp"):
                # THE security invariant: every NON-public control-plane route terminal-denies an
                # unauthenticated caller — never the shell, never data, on any method.
                assert status in (401, 403), f"control-plane {method} {path} leaked unauthenticated: {status}"
            elif method in ("GET", "HEAD"):
                # A non-/api authed GET either serves the public shell or denies — never a 5xx leak.
                assert status in (200, 401, 403), f"unexpected {status} for {method} {path}"
            else:
                # A non-/api authed NON-GET route has no shell fallback, so it must deny.
                assert status in (401, 403), f"authed non-/api {method} {path} not denied: {status}"

    # The operational probes are served PUBLIC (200) unauthenticated by their own route
    # declaration (``authed=False``) — the app owns its access declaration, so a fresh
    # access-control-on deployment answers /health, /ready without a key and without an
    # always-public prefix workaround. They are not served the SPA shell (they resolve via
    # the declared-public tier, not the shell fallback); both reach the downstream 200 here.
    for path in ("/health", "/ready"):
        sent = await _drive(mw, _http_scope(path=path, user=UnauthenticatedUser(), auth=AuthCredentials()))
        assert _status(sent) == 200

    # Hostile corpus: every form that reads as /api, or that carries an empty or dot segment,
    # is gated (401/403), never data; a form that is a non-/api path reaches the public shell.
    # The guard reasons on the canonical form of the RAW target (``scope["path"]``/``raw_path``),
    # the SAME form the router matches — a leading ``//`` is refused, and ``/api%2Fx``'s encoded
    # slash resolves to no raw-path-matched route and is gated too.
    gated = ("/%61pi/x", "/agents/../api/secret", "/api/../agents", "/api%2Fx", "//api/x")
    shell = ("/agents/x", "/API/x")
    for path in gated:
        sent = await _drive(mw, _http_scope(path=path, user=UnauthenticatedUser(), auth=AuthCredentials()))
        assert _status(sent) in (401, 403), f"hostile {path} was not gated"
    for path in shell:
        sent = await _drive(mw, _http_scope(path=path, user=UnauthenticatedUser(), auth=AuthCredentials()))
        assert _status(sent) == 200, f"hostile {path} did not reach the shell"


# -- Refusal audit lines at ResourceGuard._deny ------------------------------
#
# The route-authorization refusals (the common ones) are answered at ``_deny``,
# ABOVE the inner AuditLogMiddleware, so this is where they must be audited.


async def test_protected_route_unauthenticated_emits_one_unauthenticated_refusal_line(caplog):
    mw = ResourceGuardMiddleware(_make_app({}), _FakeVerifier(["u1"]), PUBLIC_ID)
    scope = _http_scope(user=UnauthenticatedUser(), auth=AuthCredentials())
    with caplog.at_level(logging.INFO):
        sent = await _drive(mw, scope)
    assert _status(sent) == 401
    match = only_audit_line(caplog, AUDIT_REJECT_LINE)
    # No caller bound → the ``unauthenticated`` marker; a 401 carries no reason.
    assert match.group("principal") == "unauthenticated"
    assert match.group("status") == "401"
    assert match.group("reason") is None


async def test_scope_miss_emits_one_refusal_line_with_the_real_caller_and_scope_miss(caplog):
    mw = ResourceGuardMiddleware(_make_app({}), _FakeVerifier(["needed"]), PUBLIC_ID)
    scope = _http_scope(user=_authed_user("u1"), auth=AuthCredentials(["other"]))
    with caplog.at_level(logging.INFO):
        sent = await _drive(mw, scope)
    assert _status(sent) == 403
    match = only_audit_line(caplog, AUDIT_REJECT_LINE)
    # An authenticated-but-unauthorized caller: the REAL client id, and ``scope-miss``
    # so the line is distinguishable from a public route the app answers 403.
    assert match.group("principal") == "u1"
    assert match.group("status") == "403"
    assert match.group("reason") == "scope-miss"


async def test_route_unconfigured_emits_one_refusal_line_with_route_unconfigured(caplog):
    mw = ResourceGuardMiddleware(_make_app({}), _FakeVerifier([]), PUBLIC_ID)
    scope = _http_scope(user=_authed_user("u2"), auth=AuthCredentials(["x"]))
    with caplog.at_level(logging.INFO):
        sent = await _drive(mw, scope)
    assert _status(sent) == 403
    match = only_audit_line(caplog, AUDIT_REJECT_LINE)
    assert match.group("principal") == "u2"
    assert match.group("status") == "403"
    assert match.group("reason") == "route-unconfigured"


async def test_resolve_error_emits_one_refusal_line_with_resolve_error(caplog):
    mw = ResourceGuardMiddleware(_make_app({}), _RaisingVerifier(), PUBLIC_ID)
    with caplog.at_level(logging.INFO):
        sent = await _drive(mw, _http_scope(user=_authed_user("u3"), auth=AuthCredentials(["x"])))
    assert _status(sent) == 403
    match = only_audit_line(caplog, AUDIT_REJECT_LINE)
    assert match.group("reason") == "resolve-error"


async def test_websocket_deny_writes_no_audit_line(caplog):
    # The trail is http-shaped (as AuditLogMiddleware is): a websocket deny closes the
    # socket and audits nothing.
    mw = ResourceGuardMiddleware(_make_app({}), _FakeVerifier([]), PUBLIC_ID)
    with caplog.at_level(logging.INFO):
        sent = await _drive(mw, _ws_scope(user=UnauthenticatedUser(), auth=AuthCredentials()))
    assert sent == [{"type": "websocket.close", "code": 1008}]
    assert audit_lines(caplog) == []


async def test_disabled_switch_writes_no_refusal_line(caplog, monkeypatch):
    # Off means no refusal line at all — the deny still happens, but nothing is audited.
    from tai42_skeleton.settings.audit_log import AuditLogSettings

    monkeypatch.setattr(middleware_module, "audit_log_settings", lambda: AuditLogSettings(enable=False))
    mw = ResourceGuardMiddleware(_make_app({}), _FakeVerifier(["u1"]), PUBLIC_ID)
    with caplog.at_level(logging.INFO):
        sent = await _drive(mw, _http_scope(user=UnauthenticatedUser(), auth=AuthCredentials()))
    assert _status(sent) == 401
    assert audit_lines(caplog) == []


async def test_admitted_request_emits_its_accept_line_and_no_refusal_line(caplog):
    # Production order: ResourceGuard (outer) wraps AuditLogMiddleware (inner). An
    # ADMITTED request passes the guard into the audit middleware, which writes the
    # normal accept line (the bound caller, no ``reason=``); a DENIED request is
    # answered at the guard and never reaches the inner audit line — exactly one
    # refusal line, no accept line.
    admitted = ResourceGuardMiddleware(AuditLogMiddleware(_make_app({})), _FakeVerifier(["res-a"]), PUBLIC_ID)
    with caplog.at_level(logging.INFO):
        sent = await _drive(admitted, _http_scope(user=_authed_user("u7"), auth=AuthCredentials(["res-a"])))
    assert _status(sent) == 200
    lines = audit_lines(caplog)
    assert len(lines) == 1, lines
    match = AUDIT_REJECT_LINE.fullmatch(lines[0])
    assert match is not None, lines[0]
    assert match.group("reason") is None  # accept line: no refusal cause
    assert match.group("principal") == "u7"
    assert match.group("status") == "200"

    caplog.clear()
    denied = ResourceGuardMiddleware(AuditLogMiddleware(_make_app({})), _FakeVerifier(["needed"]), PUBLIC_ID)
    with caplog.at_level(logging.INFO):
        sent = await _drive(denied, _http_scope(user=_authed_user("u7"), auth=AuthCredentials(["other"])))
    assert _status(sent) == 403
    match = only_audit_line(caplog, AUDIT_REJECT_LINE)  # exactly one line, and it is the refusal
    assert match.group("reason") == "scope-miss"
    assert match.group("status") == "403"


@pytest.mark.parametrize("path", ["/api/probe", "/mcp"], ids=["rest-route", "mcp-transport"])
def test_the_gate_off_served_stack_binds_the_deployment_principal_and_audits_it(monkeypatch, caplog, path: str):
    """The stack the server builds with access control off: a REST route and the MCP transport
    both run with the ``deployment`` caller id and execution identity bound, and the audit line,
    read after the app returns, names it."""
    from starlette.applications import Starlette
    from starlette.responses import PlainTextResponse
    from starlette.routing import Route
    from starlette.testclient import TestClient
    from tai42_kit.settings import reset_all_settings

    from tai42_skeleton.app import instance

    seen: dict[str, object] = {}

    class _Probe:
        async def __call__(self, scope, receive, send) -> None:
            seen["user_id"] = get_current_user_id()
            seen["identity"] = get_execution_identity()
            seen["secret_capable"] = caller_may_read_secrets()
            seen["acting"] = acting_identity()
            await PlainTextResponse("ok")(scope, receive, send)

    monkeypatch.setenv("ACCESS_CONTROL_ENABLE", "false")
    monkeypatch.setenv("TAI_AUDIT_LOG_ENABLE", "true")
    reset_all_settings()
    try:
        app = Starlette(
            routes=[Route(path, endpoint=_Probe(), methods=["POST"])],
            middleware=instance.app._base_middleware(None, stream_path="/mcp", carries_replies=False),
        )
        with caplog.at_level(logging.INFO), TestClient(app) as client:
            assert client.post(path).status_code == 200
    finally:
        reset_all_settings()

    with execution_identity_scope(DEPLOYMENT_IDENTITY):
        acting = acting_identity()
    assert acting is not None
    assert seen == {
        "user_id": "deployment",
        "identity": DEPLOYMENT_IDENTITY,
        "secret_capable": True,
        "acting": acting,
    }
    lines = audit_lines(caplog)
    assert len(lines) == 1, lines
    assert lines[0].startswith(f"audit: principal=deployment method=POST route={path} status=200 ")
