"""Behavior of ``AccessControlVerifier``.

Covers token->identity translation and the route-resolution ladder (exact,
auto-normalized, explicit patterns, dynamic patterns). The route + dynamic-pattern
reads come from the PG store (the ``FakeAccessControlPg`` seeded per test), while the
policy-version read stays plain-Redis. The store
fetchers fail closed by RAISING: a backend error (or a corrupt stored pattern)
propagates rather than being cached as a degraded empty result, so the downstream
guard denies the request loudly instead of silently.
"""

from __future__ import annotations

from importlib import import_module
from typing import Any, cast

import pytest
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from tai42_contract.access_control import OWNER_USER_ID_CLAIM
from tai42_contract.access_control.identity import ApiKeyIdentityProvider, AuthIdentity, IdentityProvider
from tai42_contract.app import tai42_app
from tai42_kit.access_control import registry
from tests._route_door import TEST_ROUTES_DOOR
from tests._route_generations import ProbeRoute, commit_generation, stage_generation

from tai42_skeleton.access_control import store as store_module
from tai42_skeleton.access_control import verifier as verifier_module
from tai42_skeleton.access_control.adapter import AuthAdapter
from tai42_skeleton.access_control.backend import IdentityProviderUnavailableError
from tai42_skeleton.access_control.settings import AccessControlSettings
from tai42_skeleton.access_control.verifier import AccessControlVerifier
from tai42_skeleton.app import instance
from tai42_skeleton.app.route_registry.registry import RouteRegistry

from .conftest import (
    FakeAccessControlPg,
    FakeRedis,
    install_access_control_stores,
)


async def _probe_handler(request: Request) -> Response:
    """A plain handler for registry fixtures."""
    return JSONResponse({"data": {}})


def _build_registry(*entries: tuple[str, list[str], bool]) -> RouteRegistry:
    """A registry carrying each ``(path, methods, public)`` entry as a handler route.

    ``public`` records the route ``authed=False`` (declared public); otherwise ``authed=True``.
    """
    registry = RouteRegistry()
    for path, methods, public in entries:
        registry.record(
            path=path,
            methods=methods,
            name=None,
            handler=_probe_handler,
            summary="s",
            tags=["t"],
            authed=not public,
            action=None if public else "read",
            request_model=None,
            response_model=None,
            no_body_reason="test fixture: response body not under test",
            public=public,
            door=TEST_ROUTES_DOOR.name,
        )
    return registry


class _Provider(IdentityProvider):
    def __init__(self, identity: AuthIdentity | None) -> None:
        self._identity = identity

    async def validate_token(self, token: str) -> AuthIdentity | None:
        return self._identity


class _SpyProvider(IdentityProvider):
    """Records that it was consulted, and answers a fixed identity/None or raises."""

    def __init__(self, identity: AuthIdentity | None = None, *, raises: Exception | None = None) -> None:
        self._identity = identity
        self._raises = raises
        self.called = 0

    async def validate_token(self, token: str) -> AuthIdentity | None:
        self.called += 1
        if self._raises is not None:
            raise self._raises
        return self._identity


class _MintProvider(ApiKeyIdentityProvider):
    """An api-key (mint-capable) provider whose owner claim is NOT stripped."""

    def __init__(self, identity: AuthIdentity) -> None:
        self._identity = identity

    async def validate_token(self, token: str) -> AuthIdentity | None:
        return self._identity

    async def provision(
        self, user_id: str, description: str, *, owner_user_id: str | None = None
    ) -> str:  # pragma: no cover - unused
        return "sk-x"

    async def revoke(self, user_id: str) -> bool:  # pragma: no cover - unused
        return False

    async def update_description(self, user_id: str, description: str) -> bool:  # pragma: no cover - unused
        return False

    async def has_identity(self, user_id: str) -> bool:  # pragma: no cover - unused
        raise NotImplementedError

    async def list_identities(self) -> list[tuple[str, str]]:  # pragma: no cover - unused
        return []


pytestmark = pytest.mark.usefixtures("isolate_reserved_paths_memo")


def _verifier(settings: AccessControlSettings | None = None, identity=None) -> AccessControlVerifier:
    return AccessControlVerifier(settings or AccessControlSettings(), providers=[_Provider(identity)])


def _wire(monkeypatch, pg: FakeAccessControlPg, redis: FakeRedis | None = None) -> None:
    """Route/pattern reads → the fake PG store; the version read → the fake Redis."""
    install_access_control_stores(monkeypatch, pg, redis or FakeRedis())


async def test_verify_token_returns_access_token_for_identity():
    v = _verifier(identity=AuthIdentity(user_id="u1", claims={"email": "a@b"}))
    token = await v.verify_token("raw")
    assert token is not None
    assert token.client_id == "u1"
    assert token.scopes == []
    assert token.claims == {"email": "a@b"}


async def test_verify_token_returns_none_when_no_identity():
    v = _verifier(identity=None)
    assert await v.verify_token("raw") is None


# -- provider chain ----------------------------------------------------------


async def test_chain_first_provider_wins_second_never_called():
    first = _SpyProvider(AuthIdentity(user_id="u1", claims={}))
    second = _SpyProvider(AuthIdentity(user_id="u2", claims={}))
    v = AccessControlVerifier(AccessControlSettings(), providers=[first, second])
    token = await v.verify_token("raw")
    assert token is not None
    assert token.client_id == "u1"
    assert first.called == 1
    assert second.called == 0  # short-circuit on first non-None


async def test_chain_falls_through_on_none():
    first = _SpyProvider(None)
    second = _SpyProvider(AuthIdentity(user_id="u2", claims={}))
    v = AccessControlVerifier(AccessControlSettings(), providers=[first, second])
    token = await v.verify_token("raw")
    assert token is not None
    assert token.client_id == "u2"
    assert first.called == 1
    assert second.called == 1


async def test_chain_all_none_returns_none():
    first = _SpyProvider(None)
    second = _SpyProvider(None)
    v = AccessControlVerifier(AccessControlSettings(), providers=[first, second])
    assert await v.verify_token("raw") is None


async def test_chain_error_propagates_and_never_reaches_next_provider():
    # A provider error propagates even when a later provider would match — an
    # unreachable primary must never silently shift auth onto a weaker provider.
    first = _SpyProvider(raises=RuntimeError("provider store down"))
    second = _SpyProvider(AuthIdentity(user_id="u2", claims={}))
    v = AccessControlVerifier(AccessControlSettings(), providers=[first, second])
    with pytest.raises(RuntimeError, match="provider store down"):
        await v.verify_token("raw")
    assert second.called == 0


class _KeyProvider(IdentityProvider):
    """Accepts one key, as the user of that name."""

    def __init__(self, key: str) -> None:
        self._key = key

    async def validate_token(self, token: str) -> AuthIdentity | None:
        return AuthIdentity(user_id=token, claims={}) if token == self._key else None


@pytest.mark.parametrize("staged", [[], ["idp-a"]], ids=["none-registered-yet", "one-of-two-registered"])
async def test_a_first_check_during_a_reload_that_then_fails_keeps_every_valid_key_working(
    active_auth_providers: dict[str, Any], staged: list[str]
) -> None:
    active_auth_providers.update({"idp-b": _KeyProvider("key-b"), "idp-a": _KeyProvider("key-a")})
    with registry.registrations_fresh(), tai42_app.bound(instance.app):
        for name in ("idp-a", "idp-b"):
            registry.register_identity_provider(name, lambda _settings: _KeyProvider("unused"))
        adapter = AuthAdapter(AccessControlSettings())
        registry.begin_staging()
        registry.reset_registry()
        for name in staged:
            registry.register_identity_provider(name, lambda _settings: _KeyProvider("unused"))
        during = await adapter.verify_token("key-b")
        registry.abort_staging()
        after = [await adapter.verify_token(key) for key in ("key-a", "key-b")]
    assert during is not None
    assert [token.client_id for token in after if token is not None] == ["key-a", "key-b"]


async def test_a_check_with_no_live_provider_is_unavailable_and_remembered_by_nothing(
    active_auth_providers: dict[str, Any],
) -> None:
    with registry.registrations_fresh(), tai42_app.bound(instance.app):
        adapter = AuthAdapter(AccessControlSettings())
        with pytest.raises(IdentityProviderUnavailableError):
            await adapter.verify_token("key-a")
        active_auth_providers["idp-a"] = _KeyProvider("key-a")
        assert await adapter.verify_token("key-a") is not None


async def test_owner_claim_stripped_from_non_mint_provider():
    # An external-issuer (non-ApiKeyIdentityProvider) that returns an owner claim has
    # it stripped centrally, so downstream attenuation never honors it.
    provider = _SpyProvider(AuthIdentity(user_id="u1", claims={OWNER_USER_ID_CLAIM: "victim", "email": "a@b"}))
    v = AccessControlVerifier(AccessControlSettings(), providers=[provider])
    token = await v.verify_token("raw")
    assert token is not None
    assert OWNER_USER_ID_CLAIM not in token.claims
    assert token.claims == {"email": "a@b"}


async def test_owner_claim_kept_for_mint_provider():
    # The mint path legitimately carries the owner claim: it is preserved.
    provider = _MintProvider(AuthIdentity(user_id="k1", claims={OWNER_USER_ID_CLAIM: "owner-1"}))
    v = AccessControlVerifier(AccessControlSettings(), providers=[provider])
    token = await v.verify_token("raw")
    assert token is not None
    assert token.claims[OWNER_USER_ID_CLAIM] == "owner-1"


async def test_mint_provider_identity_with_no_owner_claim_is_denied(caplog):
    # Every api key belongs to a principal: a mint-provider identity with NO owner claim is
    # an ownerless key record — an invariant breach. The verifier fails closed (the
    # credential reads as unresolved → the caller falls through to a deny), loudly logged,
    # never a silent ownerless admission.
    import logging

    provider = _MintProvider(AuthIdentity(user_id="k1", claims={"email": "a@b"}))
    v = AccessControlVerifier(AccessControlSettings(), providers=[provider])
    with caplog.at_level(logging.ERROR):
        assert await v.verify_token("raw") is None
    assert "no owner claim" in caplog.text


async def test_always_public_path_short_circuits_without_store_query(monkeypatch):
    # A path under an operator's always-public prefix returns exactly [public] and NEVER
    # queries the store or the version counter — proven by wiring both to raise on any access.
    settings = AccessControlSettings(always_public_path_prefixes=("/portal",))
    pg = FakeAccessControlPg()
    pg.fault = ("SELECT", RuntimeError("store must not be queried"))
    redis = FakeRedis(raise_get=RuntimeError("version must not be read"))
    install_access_control_stores(monkeypatch, pg, redis)
    v = _verifier(settings)
    assert await v.resolve_resource_ids("/portal/form") == [settings.public_resource_id]
    assert await v.resolve_resource_ids("/portal") == [settings.public_resource_id]
    assert pg.executed == []


async def test_resolve_exact_route_match(monkeypatch):
    settings = AccessControlSettings()
    pg = FakeAccessControlPg()
    pg.add_route("/events", "events")
    _wire(monkeypatch, pg)
    v = _verifier(settings)
    assert await v.resolve_resource_ids("/events") == ["events"]


async def test_resolve_strips_trailing_slash(monkeypatch):
    settings = AccessControlSettings()
    pg = FakeAccessControlPg()
    pg.add_route("/events", "events")
    _wire(monkeypatch, pg)
    v = _verifier(settings)
    assert await v.resolve_resource_ids("/events/") == ["events"]


async def test_resolve_auto_normalizes_uuid_and_digit(monkeypatch):
    settings = AccessControlSettings()
    pg = FakeAccessControlPg()
    pg.add_route("/items/{id}", "items")
    _wire(monkeypatch, pg)
    v = _verifier(settings)
    assert await v.resolve_resource_ids("/items/42") == ["items"]


async def test_resolve_explicit_compiled_patterns(monkeypatch):
    settings = AccessControlSettings(path_patterns={r"^/files/.*$": "/files/template"})
    pg = FakeAccessControlPg()
    pg.add_route("/files/template", "files")
    _wire(monkeypatch, pg)
    v = _verifier(settings)
    assert await v.resolve_resource_ids("/files/anything/here") == ["files"]


async def test_explicit_patterns_use_fullmatch_not_prefix(monkeypatch):
    # ``fullmatch`` semantics: a pattern for /api/x/<digits> must not let a
    # longer, more-privileged path inherit the shorter path's resource id.
    settings = AccessControlSettings(path_patterns={r"/api/x/\d+": "/api/x/template"})
    pg = FakeAccessControlPg()
    pg.add_route("/api/x/template", "xroute")
    _wire(monkeypatch, pg)
    v = _verifier(settings)
    assert await v.resolve_resource_ids("/api/x/123") == ["xroute"]
    assert await v.resolve_resource_ids("/api/x/123/delete") == []


async def test_resolve_dynamic_patterns(monkeypatch):
    settings = AccessControlSettings()
    pg = FakeAccessControlPg()
    # The dynamic pattern lives on the template url's row: /dyn/N matches the regex
    # and resolves through /dyn/template to its scope.
    pg.add_route("/dyn/template", "dynroute", pattern=r"^/dyn/\d+$")
    _wire(monkeypatch, pg)
    v = _verifier(settings)
    assert await v.resolve_resource_ids("/dyn/7") == ["dynroute"]


async def test_resolve_pattern_loops_skip_non_match_and_missing_route(monkeypatch):
    # One explicit pattern does not match the path; another matches but its template
    # has no stored route -> both loops add nothing.
    settings = AccessControlSettings(
        path_patterns={r"^/zzz$": "/t1", r"^/files/.*$": "/explicit-no-route"},
    )
    _wire(monkeypatch, FakeAccessControlPg())
    v = _verifier(settings)
    assert await v.resolve_resource_ids("/files/x") == []


async def test_reserved_prefix_path_never_resolves_public_via_route_row(monkeypatch):
    # A reserved management path pinned public (directly on its route row) must NOT
    # resolve public: the verifier drops the marker so the control plane stays
    # authenticated regardless of the route table. An otherwise-unmapped reserved path
    # then resolves to nothing and is denied downstream.
    settings = AccessControlSettings()
    pg = FakeAccessControlPg()
    pg.add_route("/api/auth/api-keys", settings.public_resource_id)
    # A path equal to the reserved prefix itself (not just a route beneath it) is also
    # dropped — the exact-match branch of the reserved check, not only the child branch.
    pg.add_route("/api/auth", settings.public_resource_id)
    _wire(monkeypatch, pg)
    v = _verifier(settings)
    assert await v.resolve_resource_ids("/api/auth/api-keys") == []
    assert await v.resolve_resource_ids("/api/auth") == []


async def test_reserved_prefix_path_never_resolves_public_via_pattern(monkeypatch):
    # The pattern channel cannot open the control plane either: an unreserved url pinned
    # public with a dynamic pattern that fullmatches a reserved path resolves the marker
    # for that reserved path, but the verifier drops it — the reserved prefix is never
    # public no matter which write channel produced the mapping.
    settings = AccessControlSettings()
    pg = FakeAccessControlPg()
    pg.add_route("/decoy", settings.public_resource_id, pattern=r"^/api/auth/.*$")
    _wire(monkeypatch, pg)
    v = _verifier(settings)
    assert await v.resolve_resource_ids("/api/auth/api-keys") == []
    # A non-reserved path the same pattern would not match is unaffected by the drop.
    assert await v.resolve_resource_ids("/decoy") == [settings.public_resource_id]


async def test_reserved_prefix_drop_leaves_protected_id(monkeypatch):
    # Dropping the marker never removes a protected id: a reserved path that also
    # resolves a real scope stays protected (the drop only strips the public marker).
    settings = AccessControlSettings()
    pg = FakeAccessControlPg()
    pg.add_route("/api/auth/api-keys", settings.public_resource_id)
    pg.add_route("/protected-template", "admin", pattern=r"^/api/auth/api-keys$")
    _wire(monkeypatch, pg)
    v = _verifier(settings)
    assert await v.resolve_resource_ids("/api/auth/api-keys") == ["admin"]


async def test_public_exact_and_protected_pattern_both_resolve(monkeypatch):
    # Cross-tier deny-wins: a path that is BOTH a public exact match AND covered
    # by a protected dynamic pattern must resolve to BOTH ids. A short-circuit on
    # the exact tier would drop the protected id, and the guard would serve the
    # route as public-only with no auth.
    settings = AccessControlSettings()
    pg = FakeAccessControlPg()
    pg.add_route("/mixed", "public")
    pg.add_route("/protected-template", "protected", pattern=r"^/mixed$")
    _wire(monkeypatch, pg)
    v = _verifier(settings)
    assert set(await v.resolve_resource_ids("/mixed")) == {"public", "protected"}


async def test_every_row_of_one_pattern_resolves(monkeypatch):
    settings = AccessControlSettings()
    pg = FakeAccessControlPg()
    pg.add_route("/protected-template", "protected", pattern=r"^/mixed$")
    pg.add_route("/public-template", "public", pattern=r"^/mixed$")
    _wire(monkeypatch, pg)
    v = _verifier(settings)
    assert set(await v.resolve_resource_ids("/mixed")) == {"public", "protected"}


async def test_public_auto_normalized_and_protected_explicit_pattern_both_resolve(monkeypatch):
    # Same deny-wins guarantee across the auto-normalized tier and an explicit
    # pattern: an auto-normalized public match must not short-circuit past a
    # protected explicit-pattern match on the same path.
    settings = AccessControlSettings(path_patterns={r"^/items/\d+$": "/protected-template"})
    pg = FakeAccessControlPg()
    pg.add_route("/items/{id}", "public")
    pg.add_route("/protected-template", "protected")
    _wire(monkeypatch, pg)
    v = _verifier(settings)
    assert set(await v.resolve_resource_ids("/items/42")) == {"public", "protected"}


async def test_resolve_unknown_route_returns_empty(monkeypatch):
    settings = AccessControlSettings()
    _wire(monkeypatch, FakeAccessControlPg())
    v = _verifier(settings)
    assert await v.resolve_resource_ids("/nope") == []


def test_normalize_auto_substitutions():
    v = _verifier()
    uuid = "/u/123e4567-e89b-12d3-a456-426614174000"
    assert v._normalize_auto(uuid) == "/u/{uuid}"
    assert v._normalize_auto("/n/55") == "/n/{id}"


def test_normalize_auto_uppercase_uuid():
    # UUID matching is case-insensitive: an uppercase UUID segment normalizes
    # to /{uuid} just like a lowercase one.
    v = _verifier()
    assert v._normalize_auto("/u/123E4567-E89B-12D3-A456-426614174000") == "/u/{uuid}"


async def test_dynamic_patterns_empty_when_no_hash(monkeypatch):
    settings = AccessControlSettings()
    _wire(monkeypatch, FakeAccessControlPg())
    v = _verifier(settings)
    assert await v._raw_fetch_dynamic_patterns() == []


async def test_dynamic_patterns_raises_on_uncompilable_regex(monkeypatch):
    """A corrupt stored pattern is malformed config, not an empty result: it is
    surfaced loudly rather than silently dropped from the matched set."""
    settings = AccessControlSettings()
    pg = FakeAccessControlPg()
    pg.add_route("/bad", "s1", pattern="(")
    pg.add_route("/ok", "s2", pattern=r"^/ok$")
    _wire(monkeypatch, pg)
    v = _verifier(settings)
    with pytest.raises(ValueError, match="malformed dynamic route pattern"):
        await v._raw_fetch_dynamic_patterns()


async def test_dynamic_patterns_raises_on_error_is_fail_closed(monkeypatch):
    """A dynamic-pattern fetch error fails closed by RAISING, so the cache never keeps
    a degraded empty result and the request is denied loudly downstream."""
    settings = AccessControlSettings()
    pg = FakeAccessControlPg()
    pg.fault = ("SELECT pattern, url FROM access_control_routes", RuntimeError("pg down"))
    _wire(monkeypatch, pg)
    v = _verifier(settings)
    with pytest.raises(RuntimeError, match="pg down"):
        await v._raw_fetch_dynamic_patterns()


async def test_raw_fetch_route_hit(monkeypatch):
    settings = AccessControlSettings()
    pg = FakeAccessControlPg()
    pg.add_route("/x", "routex")
    _wire(monkeypatch, pg)
    v = _verifier(settings)
    assert await v._raw_fetch_route("/x") == "routex"


async def test_raw_fetch_route_raises_on_error_is_fail_closed(monkeypatch):
    """A route-map fetch error fails closed by RAISING, so the cache never keeps a
    degraded ``None`` and the request is denied loudly rather than silently."""
    settings = AccessControlSettings()
    pg = FakeAccessControlPg()
    pg.fault = ("SELECT scope_id FROM access_control_routes", RuntimeError("pg down"))
    _wire(monkeypatch, pg)
    v = _verifier(settings)
    with pytest.raises(RuntimeError, match="pg down"):
        await v._raw_fetch_route("/x")


async def test_route_repoint_visible_to_warm_cache_after_version_bump(monkeypatch):
    """A route re-point via management is visible to a second reader the instant
    the policy version is bumped, WITHOUT waiting out the cache ttl — the verifier
    route cache is version-aware, mirroring the policy cache."""
    from tai42_skeleton.access_control import management

    settings = AccessControlSettings()
    pg = FakeAccessControlPg()
    redis = FakeRedis(strings={})
    install_access_control_stores(monkeypatch, pg, redis)

    await management.add_url_to_scope("weak", "/admin")
    v = _verifier(settings)
    # Warm the route cache at the current version.
    assert await v.resolve_resource_ids("/admin") == ["weak"]

    # A store write that bypasses the management writer changes the row WITHOUT bumping
    # the version: the warm cache still serves the old scope (proves the cache is warm).
    await store_module.access_control_store().place_routes([store_module.scope_route("strong", "/admin")])
    assert await v.resolve_resource_ids("/admin") == ["weak"]

    # The management writer bumps the version after its write → cross-worker cache miss,
    # the re-point is visible immediately without waiting out the ttl.
    await management.add_url_to_scope("stronger", "/admin")
    assert await v.resolve_resource_ids("/admin") == ["stronger"]


async def test_dynamic_pattern_change_visible_after_version_bump(monkeypatch):
    """The dynamic-pattern cache is version-aware too: a pattern registered after
    the cache warmed is visible once the version is bumped, without the ttl."""
    from tai42_skeleton.access_control import policy_version

    settings = AccessControlSettings()
    pg = FakeAccessControlPg()
    redis = FakeRedis(strings={})
    install_access_control_stores(monkeypatch, pg, redis)

    v = _verifier(settings)
    # Warm the dynamic-pattern cache while empty.
    assert await v.resolve_resource_ids("/dyn/7") == []

    # Register a dynamic pattern + its route straight in the store, WITHOUT bumping: the
    # warm empty cache still resolves nothing.
    await store_module.access_control_store().place_routes(
        [store_module.scope_route("dynroute", "/dyn/template", pattern=r"^/dyn/\d+$")]
    )
    assert await v.resolve_resource_ids("/dyn/7") == []

    # Bump the version → both the route and the dynamic-pattern caches miss and
    # re-read, so the new pattern-scoped route resolves.
    await policy_version.bump_policy_version()
    assert await v.resolve_resource_ids("/dyn/7") == ["dynroute"]


# -- SPA-shell public fallback + path canonicalization -----------------------
#
# The last resolution tier: a GET to an UNMAPPED, non-/api, non-/mcp canonical path
# that is NOT a registered route resolves public so a deep-link refresh reaches the
# dataless SPA shell. Every classification runs on ONE canonical path form.


async def test_spa_fallback_unmapped_get_is_public(monkeypatch):
    settings = AccessControlSettings()
    _wire(monkeypatch, FakeAccessControlPg())
    v = _verifier(settings)
    assert await v.resolve_resource_ids("/agents", method="GET") == [settings.public_resource_id]
    # Any inner Studio route, too.
    assert await v.resolve_resource_ids("/agents/123/detail", method="GET") == [settings.public_resource_id]


async def test_spa_fallback_only_fires_for_get(monkeypatch):
    settings = AccessControlSettings()
    _wire(monkeypatch, FakeAccessControlPg())
    v = _verifier(settings)
    # A non-GET method never opens the shell (it would be a mutation on an unmapped path).
    assert await v.resolve_resource_ids("/agents", method="POST") == []
    # An unspecified method is fail-closed: the fallback never fires.
    assert await v.resolve_resource_ids("/agents", method=None) == []
    assert await v.resolve_resource_ids("/agents") == []


@pytest.mark.usefixtures("route_registry_restored")
def test_spa_fallback_skips_registered_operational_routes():
    # The SPA-shell fallback never opens a REGISTERED route: a GET to a served non-/api
    # route is in the DERIVED reserved set, so the shell tier skips it.
    from tai42_skeleton.app.route_registry.registry import route_registry

    commit_generation(route_registry, ProbeRoute("/health"), ProbeRoute("/ready"))
    settings = AccessControlSettings()
    for path in ("/health", "/ready"):
        assert verifier_module.spa_shell_fallback_admits(path, "GET", settings) is False


async def test_spa_fallback_skips_openapi_via_supplement(monkeypatch):
    # /openapi.json is not a live registered route; the supplement keeps the fallback
    # from serving the shell for the conventional OpenAPI document path.
    settings = AccessControlSettings()
    _wire(monkeypatch, FakeAccessControlPg())
    v = _verifier(settings)
    assert await v.resolve_resource_ids("/openapi.json", method="GET") == []


async def test_spa_fallback_never_opens_api(monkeypatch):
    settings = AccessControlSettings()
    _wire(monkeypatch, FakeAccessControlPg())
    v = _verifier(settings)
    assert await v.resolve_resource_ids("/api/anything", method="GET") == []


async def test_spa_fallback_deny_wins_over_explicit_protected_mapping(monkeypatch):
    # An operator who explicitly mapped /agents to a protected scope keeps it protected:
    # the fallback fires ONLY when the route table resolved nothing.
    settings = AccessControlSettings()
    pg = FakeAccessControlPg()
    pg.add_route("/agents", "agents-scope")
    _wire(monkeypatch, pg)
    v = _verifier(settings)
    assert await v.resolve_resource_ids("/agents", method="GET") == ["agents-scope"]


async def test_spa_fallback_reserved_prefix_stays_gated(monkeypatch):
    # A reserved-prefix path (also under /api) never opens via the fallback.
    settings = AccessControlSettings()
    _wire(monkeypatch, FakeAccessControlPg())
    v = _verifier(settings)
    assert await v.resolve_resource_ids("/api/auth/whatever", method="GET") == []


async def test_spa_fallback_master_switch_off(monkeypatch):
    settings = AccessControlSettings(spa_shell_public=False)
    _wire(monkeypatch, FakeAccessControlPg())
    v = _verifier(settings)
    assert await v.resolve_resource_ids("/agents", method="GET") == []


@pytest.mark.usefixtures("route_registry_restored")
async def test_spa_reserved_set_is_derived_not_static(monkeypatch):
    # A NEWLY registered non-/api GET route is automatically in the derived reserved set
    # (the fallback skips it) with NO settings change — pins the no-static-list property.
    from tai42_skeleton.app.route_registry.registry import route_registry

    commit_generation(
        route_registry,
        ProbeRoute("/newpage"),
        ProbeRoute("/api/agents"),  # /api excluded
        ProbeRoute("/webhook/{topic}"),  # templated excluded
    )
    assert verifier_module.served_reserved_get_paths() == frozenset({"/newpage"})
    settings = AccessControlSettings()
    _wire(monkeypatch, FakeAccessControlPg())
    v = _verifier(settings)
    # The freshly declared route is reserved with no static list edit: the shell tier skips it
    # and the declared-protection tier gates it.
    assert verifier_module.spa_shell_fallback_admits("/newpage", "GET", settings) is False
    assert await v.resolve_resource_ids("/newpage", method="GET") == ["*"]
    # A genuinely unmapped, unregistered path still reaches the shell.
    assert await v.resolve_resource_ids("/otherpage", method="GET") == [settings.public_resource_id]


def test_mounted_transport_surfaces_are_not_in_the_derived_reserved_set():
    # A mounted transport path is concrete, non-/api and GET — the shape the derivation
    # otherwise reserves — but the SPA shell never answers for it: its mount matches first
    # and gates it on the credential. It is no part of the shell's reserved set.
    from types import SimpleNamespace

    routes = [
        SimpleNamespace(path="/sse", methods=("GET",), mounted=True),
        SimpleNamespace(path="/ready", methods=("GET",), mounted=False),
    ]
    assert verifier_module.registered_reserved_get_paths(cast(Any, routes)) == frozenset({"/ready"})


@pytest.mark.usefixtures("route_registry_restored")
async def test_a_reload_added_route_is_reserved_once_its_generation_commits(monkeypatch):
    # The HTTP-edge verifier is built once and baked into the ASGI stack, so the same
    # instance answers across a reload: its reserved set follows the committed generation,
    # or a reload-added route is served the anonymous SPA shell.
    from tai42_skeleton.app.route_registry.registry import route_registry

    settings = AccessControlSettings()
    _wire(monkeypatch, FakeAccessControlPg())
    v = _verifier(settings)  # one persistent verifier across the reload

    # Pre-reload surface: /status is NOT a served route, so a GET reaches the shell.
    commit_generation(route_registry)
    assert await v.resolve_resource_ids("/status", method="GET") == [settings.public_resource_id]

    # The reload builds a generation that serves an authed GET /status: the epoch serves it
    # only once that generation commits.
    stage_generation(route_registry, ProbeRoute("/status"))
    assert await v.resolve_resource_ids("/status", method="GET") == [settings.public_resource_id]
    route_registry.commit_staging()
    assert verifier_module.spa_shell_fallback_admits("/status", "GET", settings) is False
    assert await v.resolve_resource_ids("/status", method="GET") == ["*"]


def test_the_served_reserved_set_follows_the_committed_generation(route_registry_restored: None) -> None:
    # A route served by one generation and left out of the next is reserved while served and
    # reaches the shell once the next generation commits, though the dedup map keeps it.
    from tai42_skeleton.app.route_registry.registry import route_registry

    settings = AccessControlSettings()
    commit_generation(route_registry, ProbeRoute("/probe-status"))
    assert verifier_module.spa_shell_fallback_admits("/probe-status", "GET", settings) is False

    commit_generation(route_registry)

    assert any(meta.path == "/probe-status" for meta in route_registry.routes())
    assert verifier_module.spa_shell_fallback_admits("/probe-status", "GET", settings) is True


# -- Canonicalization bypass corpus: one canonical form, segment-aware prefixes


async def test_canonicalization_bypass_corpus(monkeypatch):
    settings = AccessControlSettings()
    _wire(monkeypatch, FakeAccessControlPg())
    v = _verifier(settings)
    public = [settings.public_resource_id]

    # ``%61`` decodes once to ``a`` → /api/x, an unmapped /api path — gated (never shell).
    assert await v.resolve_resource_ids("/%61pi/x", method="GET") == []
    # Duplicate leading slash collapses to /api/x — gated.
    assert await v.resolve_resource_ids("//api/x", method="GET") == []
    # Dot-resolution first: /api/../agents is genuinely /agents — shell-public.
    assert await v.resolve_resource_ids("/api/../agents", method="GET") == public
    # …and /agents/../api/secret is genuinely /api/secret — gated.
    assert await v.resolve_resource_ids("/agents/../api/secret", method="GET") == []
    # An encoded slash (%2F) keeps the key one segment (canonical /api%2Fx), which the ASGI
    # router would decode to a real /api/ segment and route elsewhere. It resolves to no
    # raw-path-matched route, so it is denied fail-closed rather than served as the shell.
    assert await v.resolve_resource_ids("/api%2Fx", method="GET") == []
    # Case-sensitive: /API is not the lowercase /api mount, so it never reaches API
    # DATA; shell-or-deny is acceptable (here: the shell).
    assert await v.resolve_resource_ids("/API/x", method="GET") == public


async def test_malformed_paths_denied(monkeypatch):
    # A NUL / control / backslash path is malformed → fail-closed deny, never the shell.
    settings = AccessControlSettings()
    _wire(monkeypatch, FakeAccessControlPg())
    v = _verifier(settings)
    for bad in ("/agents\x00", "/agents\\admin", "/agents\x1f"):
        assert await v.resolve_resource_ids(bad, method="GET") == []


# -- Declared-public tier: registered probes and doors served public by their declaration --
#
# A request to a registered non-/api route DECLARED public (``authed=False``) resolves public
# straight from its registration — per served method, with NO always-public entry and NO route
# row — so a fresh access-control-on deployment serves /health, /ready without a 403.
# ``acknowledged_public_routes`` is a BOOT sign-off; the runtime no longer consults it. The
# declaration is authoritative above the route table, and the control plane can never enter it.


async def test_declared_public_probe_is_public(monkeypatch):
    # /health and /ready are registered non-/api public GET routes. With NO always-public
    # prefix covering them and NO route row, they resolve to exactly [public] by declaration.
    settings = AccessControlSettings()
    # Prove they are NOT covered by an always-public prefix — the declaration is what
    # resolves them to public, not an always-public short-circuit.
    assert not any(p in ("/health", "/ready") for p in settings.always_public_path_prefixes)
    monkeypatch.setattr(
        verifier_module, "route_registry", _build_registry(("/health", ["GET"], True), ("/ready", ["GET"], True))
    )
    _wire(monkeypatch, FakeAccessControlPg())
    v = _verifier(settings)
    for path in ("/health", "/ready"):
        assert await v.resolve_resource_ids(path, method="GET") == [settings.public_resource_id]


async def test_declared_public_probe_canonicalizes_trailing_slash(monkeypatch):
    # The tier keys on the single canonical path: a trailing-slash probe (/health/) is
    # canonicalized to /health and still resolves public, so a proxy or client that appends
    # a slash does not fall through to a 403.
    settings = AccessControlSettings()
    monkeypatch.setattr(verifier_module, "route_registry", _build_registry(("/health", ["GET"], True)))
    _wire(monkeypatch, FakeAccessControlPg())
    v = _verifier(settings)
    assert await v.resolve_resource_ids("/health/", method="GET") == [settings.public_resource_id]


async def test_declared_public_probe_serves_get_and_head_not_other_methods(monkeypatch):
    # GET and HEAD open a public probe (HEAD rides with GET by construction, so a HEAD
    # healthcheck is not denied); a method the route does not declare, or an unspecified
    # method, never does.
    settings = AccessControlSettings()
    monkeypatch.setattr(verifier_module, "route_registry", _build_registry(("/health", ["GET"], True)))
    _wire(monkeypatch, FakeAccessControlPg())
    v = _verifier(settings)
    assert await v.resolve_resource_ids("/health", method="GET") == [settings.public_resource_id]
    assert await v.resolve_resource_ids("/health", method="HEAD") == [settings.public_resource_id]
    assert await v.resolve_resource_ids("/health", method="POST") == []
    assert await v.resolve_resource_ids("/health", method=None) == []
    assert await v.resolve_resource_ids("/health") == []


async def test_declared_public_wins_over_a_protected_route_row(monkeypatch):
    # The declaration is authoritative ABOVE the route table: a declared-public route a later
    # operator pinned to a protected scope still resolves public — a row no longer re-protects
    # a declared-public route of any path shape (the declaration short-circuits above the table).
    settings = AccessControlSettings()
    monkeypatch.setattr(verifier_module, "route_registry", _build_registry(("/health", ["GET"], True)))
    pg = FakeAccessControlPg()
    pg.add_route("/health", "ops-only")
    _wire(monkeypatch, pg)
    v = _verifier(settings)
    assert await v.resolve_resource_ids("/health", method="GET") == [settings.public_resource_id]


async def test_declared_public_grant_does_not_need_acknowledgment(monkeypatch):
    # Acknowledgment is a BOOT sign-off, not a runtime gate: a registered public GET resolves
    # public by its declaration even when the path is not in ``acknowledged_public_routes``.
    settings = AccessControlSettings()
    assert "/internal-probe" not in settings.acknowledged_public_routes
    monkeypatch.setattr(verifier_module, "route_registry", _build_registry(("/internal-probe", ["GET"], True)))
    _wire(monkeypatch, FakeAccessControlPg())
    v = _verifier(settings)
    assert await v.resolve_resource_ids("/internal-probe", method="GET") == [settings.public_resource_id]


async def test_unregistered_path_is_not_public_even_if_acknowledged(monkeypatch):
    # An acknowledged path that is NOT a registered route does not gain public: ``match``
    # finds no route and, with the SPA-shell fallback OFF so nothing masks the result, an
    # acknowledged-but-unregistered /health resolves to nothing.
    monkeypatch.setattr(verifier_module, "route_registry", RouteRegistry())  # empty registry
    settings = AccessControlSettings(spa_shell_public=False)
    assert "/health" in settings.acknowledged_public_routes
    _wire(monkeypatch, FakeAccessControlPg())
    v = _verifier(settings)
    assert await v.resolve_resource_ids("/health", method="GET") == []


async def test_declared_public_tier_reserved_prefix_never_public(monkeypatch):
    # Belt-and-suspenders runtime guard for invariant (b): even a registered public route
    # under a reserved prefix is dropped by the tier's ``_is_reserved_prefix`` guard. Mark a
    # NON-/api registered public path reserved — the reserved guard must still deny it.
    settings = AccessControlSettings(reserved_public_pin_prefixes=("/api/auth", "/control"))
    monkeypatch.setattr(verifier_module, "route_registry", _build_registry(("/control", ["GET"], True)))
    _wire(monkeypatch, FakeAccessControlPg())
    v = _verifier(settings)
    assert await v.resolve_resource_ids("/control", method="GET") == []


# -- The plugin studio-asset door and an operator's always-public route patterns ------


async def test_plugin_studio_asset_is_public(monkeypatch):
    # The plugin studio-asset door (/api/plugins/{name}/studio/{path}, registered
    # authed=False) resolves public through its declaration (the declared-public tier),
    # with the always-public route pattern list at its empty default.
    settings = AccessControlSettings()
    _wire(monkeypatch, FakeAccessControlPg())
    v = _verifier(settings)
    for path in (
        "/api/plugins/tai42_example_plugin/studio/main-abc123.css",
        "/api/plugins/x/studio/nested/asset.js",
    ):
        assert await v.resolve_resource_ids(path, method="GET") == [settings.public_resource_id]


async def test_plugin_list_not_public_and_bare_studio_publics_harmlessly(monkeypatch, bound_app):
    # The authed /api/plugins LIST is genuinely non-public: it carries no ``public``
    # declaration, so it is never granted the public
    # id. With no operator row it resolves to the universal scope ``["*"]`` via the
    # declared-protection tier — a registered authenticated surface a role-holder reaches,
    # a scoped key does not — NOT the public id.
    #
    # The bare /api/plugins/{name}/studio (no asset) now resolves ['public'] via the
    # owner-agnostic declared-public tier: ``route_registry.match`` reports the CORE
    # studio-asset route ``/api/plugins/{name}/studio/{path:path}`` (public=True) as the
    # owner of that concrete path, because the shape algebra lets the terminal
    # ``{path:path}`` swallow an EMPTY tail. This grant is HARMLESS: no handler serves the
    # bare path — Starlette requires the ``/`` before ``{path:path}`` so it never routes
    # ``/api/plugins/x/studio`` to the asset handler (it 404s), and the trailing-slash
    # form routes with ``path=""`` which the handler 404s (not in the integrity set, not a
    # file). A public grant on a path that serves no data is inert; the security invariant
    # "no non-public route serving data is reachable unauthenticated" is unaffected.
    settings = AccessControlSettings()
    _wire(monkeypatch, FakeAccessControlPg())
    v = _verifier(settings)
    assert await v.resolve_resource_ids("/api/plugins", method="GET") == ["*"]
    assert await v.resolve_resource_ids("/api/plugins/x/studio", method="GET") == [settings.public_resource_id]


async def test_studio_asset_public_alone_despite_protected_route_row(monkeypatch):
    # The declared-public tier is AUTHORITATIVE, not additive: a studio-asset path
    # that ALSO carries a protected route row resolves the public id ALONE (the row's id
    # dropped), so the door opens. An additive grant would leave {public, row-id} — deny
    # wins (CASE B) — and the ESM-imported bundle, which cannot send an auth header, 401s.
    settings = AccessControlSettings()
    pg = FakeAccessControlPg()
    pg.add_route("/api/plugins/x/studio/main-abc123.js", "plugins-scope")
    _wire(monkeypatch, pg)
    v = _verifier(settings)
    assert await v.resolve_resource_ids("/api/plugins/x/studio/main-abc123.js", method="GET") == [
        settings.public_resource_id
    ]


async def test_studio_pattern_under_reserved_prefix_denied_even_with_row(monkeypatch):
    # The authoritative carve-out never fires for a reserved path: a pattern that matches
    # a reserved control-plane path grants nothing even when a route row pins it public —
    # it falls through to the reserved-drop and, being reserved, resolves to nothing.
    settings = AccessControlSettings(always_public_route_patterns=(r"/api/auth/deep/secret",))
    pg = FakeAccessControlPg()
    pg.add_route("/api/auth/deep/secret", settings.public_resource_id)
    _wire(monkeypatch, pg)
    v = _verifier(settings)
    assert await v.resolve_resource_ids("/api/auth/deep/secret", method="GET") == []


def test_always_public_route_patterns_reserved_rejected():
    # A pattern that can match a reserved control-plane path is rejected at construction:
    # a public pattern cannot target the never-public surface.
    with pytest.raises(ValueError, match="never-public control plane"):
        AccessControlSettings(always_public_route_patterns=(r"/api/auth/.+",))


async def test_always_public_pattern_runtime_reserved_drop_backstop(monkeypatch):
    # Defense in depth: a pattern the construction guard's probes miss but that still
    # matches a reserved path is dropped at runtime — never served public.
    settings = AccessControlSettings(always_public_route_patterns=(r"/api/auth/deep/secret",))
    _wire(monkeypatch, FakeAccessControlPg())
    v = _verifier(settings)
    assert await v.resolve_resource_ids("/api/auth/deep/secret", method="GET") == []


def test_always_public_route_patterns_invalid_regex_raises():
    with pytest.raises(ValueError, match="not a valid regex"):
        AccessControlSettings(always_public_route_patterns=(r"/api/plugins/[unclosed",))


# -- declared-protection tier: a registered authed route with no row → universal scope --


async def test_registered_authed_route_with_no_rows_resolves_universal_scope(monkeypatch):
    """A fresh deployment has an empty route table. A registered, AUTHENTICATED /api
    route the operator mapped to no scope must resolve to the universal scope "*"
    (which every role-holder carries), not to [] — [] fails closed for every identity
    but the super-admin, which is the fresh-deploy bug. GET /api/tools is such a route
    (authed=True). A SCOPED key then still needs an operator row (it lacks "*")."""
    v = _verifier()
    _wire(monkeypatch, FakeAccessControlPg(), FakeRedis())
    assert await v.resolve_resource_ids("/api/tools", method="GET") == ["*"]


async def test_declared_protection_tier_requires_a_method(monkeypatch):
    """Method-less resolution (a websocket scope, a batch pre-read): no method → the tier
    cannot read the served surface → []."""
    v = _verifier()
    _wire(monkeypatch, FakeAccessControlPg(), FakeRedis())
    assert await v.resolve_resource_ids("/api/tools") == []


async def test_unregistered_api_path_still_fails_closed(monkeypatch):
    """A path the application does not serve resolves to [] — CASE A fail-closed keeps
    its meaning (super-admin only); the tier claims only REGISTERED authed surfaces."""
    v = _verifier()
    _wire(monkeypatch, FakeAccessControlPg(), FakeRedis())
    assert await v.resolve_resource_ids("/api/does-not-exist", method="GET") == []


@pytest.mark.usefixtures("route_registry_restored")
async def test_declared_protection_tier_claims_a_mounted_transport_from_the_registry(monkeypatch):
    """A registered MOUNTED transport (an MCP/SSE/sub-MCP surface) the operator mapped to no
    row resolves to the universal scope via the registry-derived mounted matcher. The matcher
    is built from the served generation, so a CONFIGURED (non-default) transport path is
    covered with no hard-coded literal. A GET here would otherwise fall to the public SPA shell
    (it is not under /api or /mcp); the tier claims it as an authenticated surface instead. A
    method the mount does not serve stays unresolved."""
    import_module("tai42_skeleton.routers.plugins")  # the Studio catch-all
    from tai42_skeleton.access_control import role_gate
    from tai42_skeleton.app.route_registry.registry import route_registry

    route_registry.record_mounted(
        path="/xport-sse",
        methods=["GET"],
        name="x-sse",
        summary="transport",
        door=TEST_ROUTES_DOOR.name,
        ahead_of_handlers=True,
    )
    # A TEMPLATED sub-MCP mount (``/xport-app/{path:path}``) — a concrete GET beneath it must
    # also win over the catch-all, else a GET beneath the sub-MCP mount stays shell-public.
    route_registry.record_mounted(
        path="/xport-app/{path:path}",
        methods=["GET"],
        name="x-app",
        summary="sub-mcp",
        door=TEST_ROUTES_DOOR.name,
        ahead_of_handlers=False,
    )
    served = route_registry.live_routes()
    sse_mount = next(m for m in served if m.path == "/xport-sse")
    app_mount = next(m for m in served if m.path == "/xport-app/{path:path}")
    # a mount is always an authenticated surface
    assert sse_mount.mounted
    assert sse_mount.authed
    assert app_mount.mounted
    assert app_mount.authed
    # The served generation carries the public SPA catch-all ``/{spa_path:path}`` that matches
    # every GET path ALONGSIDE the mounts — a mount must win over the catch-all, else a GET
    # transport stays shell-public.
    assert any(m.public and "{" in m.path for m in served), "expected the SPA catch-all in the registry"

    # The served-surface resolver returns the MOUNT, not the catch-all, for the GET.
    surface = role_gate.resolve_served_surface("/xport-sse", "GET")
    assert surface is not None
    assert surface.mounted
    assert surface.authed

    v = _verifier()
    _wire(monkeypatch, FakeAccessControlPg(), FakeRedis())
    # Concrete mount and a concrete path beneath the templated mount both → universal scope.
    assert await v.resolve_resource_ids("/xport-sse", method="GET") == ["*"]
    assert await v.resolve_resource_ids("/xport-app/some/tool", method="GET") == ["*"]
    # A method the mount does not serve is not a served surface → nothing (CASE A).
    assert await v.resolve_resource_ids("/xport-sse", method="POST") == []
