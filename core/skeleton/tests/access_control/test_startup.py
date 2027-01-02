"""The access-control startup checks (``access_control.startup``).

``probe_identity_provider`` resolves EVERY configured provider through the registry,
refuses an accounts provider whose declared display name is not one non-blank line, and
awaits each ``healthcheck()`` (any failure fails the boot loudly);
``check_accounts_providers_configured`` refuses to boot when a registered accounts
provider is left out of the resolution chain;
``check_accounts_providers_need_access_control`` refuses to boot when an accounts
provider is registered while access control is off; ``check_always_public_routes`` enumerates
the always-public login surface and refuses an authed mount beneath it; ``seed_roles`` and
``seed_deployment_principal`` seed the role templates and the deployment's own principal when
the skeleton store is configured.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from types import SimpleNamespace

import pytest
from pydantic import BaseModel
from tai42_contract.access_control.identity import AuthIdentity, IdentityProvider
from tai42_contract.accounts.models import LoginMethod, MemberAction, MemberEntry, MemberListing, SessionRevocation
from tai42_contract.accounts.provider import AccountsProvider
from tai42_kit.access_control import registry
from tai42_kit.accounts import registry as accounts_registry
from tai42_kit.settings import reset_all_settings
from tests._route_generations import ProbeRoute, commit_generation, record_route, stage_generation

import tai42_skeleton.access_control.startup as startup
from tai42_skeleton.access_control.deployment import DEPLOYMENT_CREATED_BY, DEPLOYMENT_KIND, DEPLOYMENT_PRINCIPAL
from tai42_skeleton.access_control.errors import AccessControlStartError
from tai42_skeleton.access_control.role_apply import apply_role
from tai42_skeleton.access_control.startup import (
    check_accounts_providers_configured,
    check_accounts_providers_need_access_control,
    check_always_public_routes,
    check_fenced_routes_resolvable,
    check_raw_path_routes_resolvable,
    check_spa_shell_public,
    probe_identity_provider,
    seed_deployment_principal,
    seed_roles,
    validate_declared_display_names,
)

from .._fakes.memory_versioned_store import MemoryVersionedStore
from .conftest import FakeAccessControlPg, FakeRedis, install_access_control_stores

# -- provider healthcheck probe ----------------------------------------------


class _SpyProvider(IdentityProvider):
    """A provider whose ``healthcheck`` records that it ran (or raises to fail boot)."""

    def __init__(self, settings, *, fail: Exception | None = None) -> None:
        self._fail = fail
        self.ran = False

    async def validate_token(self, token: str) -> AuthIdentity | None:
        return None

    async def healthcheck(self) -> None:
        self.ran = True
        if self._fail is not None:
            raise self._fail


def _bind_providers(monkeypatch: pytest.MonkeyPatch, providers: dict[str, IdentityProvider], names: list[str]) -> None:
    # Point the configured chain at the given spies and reset the settings cache so the
    # probe resolves them.
    for name, spy in providers.items():
        registry.register_identity_provider(name, lambda _settings, spy=spy: spy)
    import json

    monkeypatch.setenv("ACCESS_CONTROL_AUTH_PROVIDERS", json.dumps(names))
    reset_all_settings()


async def test_provider_probe_awaits_every_configured_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    from tai42_skeleton.app.instance import app

    first = _SpyProvider(None)
    second = _SpyProvider(None)
    _bind_providers(monkeypatch, {"spy1": first, "spy2": second}, ["spy1", "spy2"])
    try:
        await probe_identity_provider()  # no raise
    finally:
        reset_all_settings()
    assert first.ran is True
    assert second.ran is True
    # The instantiate-RECORD half: the probe records the very instance it healthchecked
    # in the epoch core, so a later request resolves it without re-instantiating.
    assert app._serving_core.active_auth_providers["spy1"] is first
    assert app._serving_core.active_auth_providers["spy2"] is second


async def test_provider_probe_first_failure_propagates(monkeypatch: pytest.MonkeyPatch) -> None:
    # A provider whose own storage is unusable fails the boot loudly; a later provider
    # is never reached (the first failure propagates).
    first = _SpyProvider(None, fail=RuntimeError("provider store unreachable"))
    second = _SpyProvider(None)
    _bind_providers(monkeypatch, {"spy1": first, "spy2": second}, ["spy1", "spy2"])
    try:
        with pytest.raises(RuntimeError, match="provider store unreachable"):
            await probe_identity_provider()
    finally:
        reset_all_settings()
    assert first.ran is True
    assert second.ran is False


async def test_provider_probe_raises_when_no_identity_provider_registered(monkeypatch: pytest.MonkeyPatch) -> None:
    # Gate enabled, chain DERIVED (no env) and the registry empty: no credential could ever
    # authenticate, so the boot fails loudly rather than minting a dead gate.
    registry.reset_registry()
    monkeypatch.delenv("ACCESS_CONTROL_AUTH_PROVIDERS", raising=False)
    reset_all_settings()
    try:
        with pytest.raises(AccessControlStartError, match="no identity provider is registered"):
            await probe_identity_provider()
    finally:
        reset_all_settings()


async def test_a_configured_provider_no_plugin_registers_is_named_with_the_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    built = _SpyProvider(None)
    _bind_providers(monkeypatch, {"spy1": built}, ["spy1", "absent"])
    try:
        with pytest.raises(AccessControlStartError) as refused:
            await probe_identity_provider()
    finally:
        reset_all_settings()
    assert str(refused.value) == (
        "access_control: identity provider 'absent' in ACCESS_CONTROL_AUTH_PROVIDERS is not loaded — add the "
        "plugin that registers it to the manifest, or take it out of the chain"
    )
    assert built.ran is False


# -- registered-vs-configured accounts check ---------------------------------


class _FakeAccountsProvider(AccountsProvider):
    def __init__(self, settings, *, display_name: object = "Alpha") -> None:
        self.settings = settings
        self._display_name = display_name

    async def validate_token(self, token: str) -> AuthIdentity | None:
        return None

    def login_methods(self) -> list[LoginMethod]:
        return []

    def display_name(self) -> str:
        return self._display_name  # pyright: ignore[reportReturnType] - a bad declaration is under test

    async def list_members(self) -> MemberListing:
        return MemberListing(members=[], invites=[])

    async def member_of(self, principal_id: str) -> MemberEntry | None:
        return None

    def member_actions(self) -> list[MemberAction]:
        return []

    async def invoke_member_action(self, action_id: str, *, target: str | None, payload: BaseModel) -> BaseModel:
        raise ValueError(action_id)

    async def revoke_session(self, token: str) -> SessionRevocation | None:
        return None


async def test_registered_but_unconfigured_accounts_provider_fails_boot(monkeypatch: pytest.MonkeyPatch) -> None:
    # A registered accounts provider missing from the chain would mint sessions that
    # never authenticate — boot must fail loudly naming it.
    accounts_registry.register_accounts_provider("acct", _FakeAccountsProvider)
    monkeypatch.setenv("ACCESS_CONTROL_AUTH_PROVIDERS", '["redis"]')
    reset_all_settings()
    try:
        with pytest.raises(AccessControlStartError, match="acct"):
            await check_accounts_providers_configured()
    finally:
        reset_all_settings()


async def test_configured_accounts_provider_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    accounts_registry.register_accounts_provider("acct", _FakeAccountsProvider)
    monkeypatch.setenv("ACCESS_CONTROL_AUTH_PROVIDERS", '["acct"]')
    reset_all_settings()
    try:
        await check_accounts_providers_configured()  # no raise
    finally:
        reset_all_settings()


@pytest.mark.parametrize(
    ("enable", "registered", "refuses"),
    [("false", True, True), ("true", True, False), ("false", False, False)],
)
async def test_accounts_provider_needs_access_control(
    monkeypatch: pytest.MonkeyPatch, enable: str, registered: bool, refuses: bool
) -> None:
    if registered:
        accounts_registry._PROVIDERS._generation.committed()["acct"] = _FakeAccountsProvider
    monkeypatch.setenv("ACCESS_CONTROL_ENABLE", enable)
    monkeypatch.setenv("ACCESS_CONTROL_AUTH_PROVIDERS", '["acct"]')
    reset_all_settings()
    try:
        if refuses:
            with pytest.raises(AccessControlStartError, match=r"\['acct'\].*ACCESS_CONTROL_ENABLE=true"):
                await check_accounts_providers_need_access_control()
        else:
            await check_accounts_providers_need_access_control()  # no raise
    finally:
        accounts_registry._PROVIDERS._generation.committed().pop("acct", None)
        reset_all_settings()


# -- declared display names --------------------------------------------------


async def test_provider_probe_refuses_a_blank_display_name_naming_the_registry_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    blank = _FakeAccountsProvider(None, display_name="")
    _bind_providers(monkeypatch, {"neutral-accounts": blank}, ["neutral-accounts"])
    try:
        with pytest.raises(
            AccessControlStartError, match="'neutral-accounts' declares an invalid display name: it is blank"
        ):
            await probe_identity_provider()
    finally:
        reset_all_settings()


@pytest.mark.parametrize(
    ("value", "reason"),
    [
        ("   ", "it is blank"),
        ("Alpha\nBeta", "it must be a single line"),
        ("Alpha\n", "it must be a single line"),
        (None, "it is not a string"),
    ],
)
def test_display_name_validation_refuses_each_invalid_declaration(value: object, reason: str) -> None:
    providers: list[tuple[str, IdentityProvider]] = [
        ("neutral-accounts", _FakeAccountsProvider(None, display_name=value))
    ]
    with pytest.raises(
        AccessControlStartError, match=f"'neutral-accounts' declares an invalid display name: {reason}$"
    ) as raised:
        validate_declared_display_names(providers)
    assert "Alpha" not in str(raised.value)


def test_display_name_validation_passes_single_line_names_and_skips_plain_identity_providers() -> None:
    validate_declared_display_names(
        [
            ("first", _FakeAccountsProvider(None, display_name="Alpha")),
            ("second", _FakeAccountsProvider(None, display_name="Beta")),
            ("identity-only", _SpyProvider(None)),
        ]
    )  # no raise


# -- role seeding gate -------------------------------------------------------


async def test_seed_roles_seeds_when_skeleton_database_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    # Access control is enabled and the skeleton database is configured, so the boot
    # seeds the default role templates into the versioned store.
    import tai42_skeleton.access_control.role_surface as role_surface

    seeded = False

    async def _seed() -> None:
        nonlocal seeded
        seeded = True

    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", "secret")
    monkeypatch.setattr(role_surface, "seed_default_roles", _seed)
    await seed_roles()
    assert seeded is True


async def test_seed_roles_skips_when_no_versioned_store(monkeypatch: pytest.MonkeyPatch) -> None:
    # Roles live in the versioned document store, so a deployment with the skeleton
    # database unconfigured seeds nothing and never opens a Postgres connection at boot.
    import tai42_skeleton.access_control.role_surface as role_surface

    async def _seed() -> None:
        raise AssertionError("seed_default_roles must not run without a versioned store")

    monkeypatch.delenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", raising=False)
    monkeypatch.setattr(role_surface, "seed_default_roles", _seed)
    await seed_roles()  # no raise, no seed


# -- the deployment's own principal seed ----------------------------------------


@pytest.fixture
def access_control_store(monkeypatch: pytest.MonkeyPatch) -> FakeAccessControlPg:
    """The access-control stores over a fake Postgres and Redis, and an empty in-memory versioned store; no seed."""
    from tai42_skeleton.versioning import store as versioning_module

    pg = FakeAccessControlPg()
    install_access_control_stores(monkeypatch, pg, FakeRedis(strings={}))
    roles_store = MemoryVersionedStore()
    monkeypatch.setattr(versioning_module, "versioned_store", lambda: roles_store)
    return pg


async def test_seed_deployment_principal_creates_its_row_under_the_editor_role(
    access_control_store: FakeAccessControlPg,
) -> None:
    from tai42_skeleton.access_control import role_surface, roles

    await role_surface.seed_default_roles()
    await seed_deployment_principal()

    row = access_control_store.principal(DEPLOYMENT_PRINCIPAL)
    assert (row["kind"], row["display_name"], row["created_by"], row["disabled"]) == (
        DEPLOYMENT_KIND,
        DEPLOYMENT_PRINCIPAL,
        DEPLOYMENT_CREATED_BY,
        False,
    )
    assert await roles.principal_roles([DEPLOYMENT_PRINCIPAL]) == {DEPLOYMENT_PRINCIPAL: roles.EDITOR_ROLE}


async def test_seed_deployment_principal_leaves_an_edited_policy_as_it_is(
    access_control_store: FakeAccessControlPg,
) -> None:
    from tai42_skeleton.access_control import role_surface

    await role_surface.seed_default_roles()
    await seed_deployment_principal()
    await apply_role(DEPLOYMENT_PRINCIPAL, "viewer")
    edited = access_control_store.policy_body(DEPLOYMENT_PRINCIPAL)

    await seed_deployment_principal()

    assert access_control_store.policy_body(DEPLOYMENT_PRINCIPAL) == edited
    assert [row["user_id"] for row in access_control_store.principals] == [DEPLOYMENT_PRINCIPAL]


async def test_seed_deployment_principal_skips_when_no_skeleton_store(monkeypatch: pytest.MonkeyPatch) -> None:
    import tai42_skeleton.access_control.principal_lifecycle as principal_lifecycle

    async def _seed(role: str) -> bool:
        raise AssertionError("seed_deployment_principal must not run without a skeleton store")

    monkeypatch.delenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", raising=False)
    monkeypatch.setattr(principal_lifecycle, "seed_deployment_principal", _seed)
    await seed_deployment_principal()  # no raise, no seed


# -- canonical route-row audit -------------------------------------------------


def _stored_rows(monkeypatch: pytest.MonkeyPatch, rows: dict[str, str]) -> None:
    from tai42_skeleton.access_control import management

    async def _mappings() -> dict[str, str]:
        return dict(rows)

    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", "secret")
    monkeypatch.setattr(management, "get_all_route_mappings", _mappings)


async def test_route_row_audit_passes_a_canonical_table(monkeypatch: pytest.MonkeyPatch) -> None:
    _stored_rows(monkeypatch, {"/": "s", "/api/x": "s", "/api/a b/{id}": "s"})
    await startup.check_route_rows_canonical()


async def test_route_row_audit_refuses_non_canonical_rows_naming_the_rows_to_correct_or_delete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stored_rows(monkeypatch, {"/api/ok": "s", "/api/x/": "s", "/api//y": "s", "/api/%00z": "s"})
    with pytest.raises(AccessControlStartError) as exc:
        await startup.check_route_rows_canonical()
    assert str(exc.value) == (
        "access_control: the route table holds non-canonical rows: ['/api/%00z', '/api//y', '/api/x/'] — "
        "correct or delete these rows in the access_control_routes table (the canonical form decodes each "
        "segment once, collapses slashes and dot segments, and drops a trailing slash; a url with no "
        "canonical form can only be deleted)"
    )


async def test_route_row_audit_skips_when_no_skeleton_store(monkeypatch: pytest.MonkeyPatch) -> None:
    from tai42_skeleton.access_control import management

    async def _mappings() -> dict[str, str]:
        raise AssertionError("the route table must not be read without a skeleton store")

    monkeypatch.delenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", raising=False)
    monkeypatch.setattr(management, "get_all_route_mappings", _mappings)
    await startup.check_route_rows_canonical()


# -- pre-auth surface guard ---------------------------------------------------


def _bind_public_check(monkeypatch: pytest.MonkeyPatch, routes: list, prefixes=("/portal",)) -> None:
    """Point the pre-auth check at fixed route metadata and operator prefixes. The check
    reads only ``.path``/``.methods``/``.authed``/``.public``/``.pre_auth`` off each entry,
    so lightweight stand-ins suffice."""
    from tai42_skeleton.app.route_registry.registry import route_registry

    monkeypatch.setattr(route_registry, "pending_routes", lambda: routes)
    _bind_public_prefixes(monkeypatch, prefixes)


def _bind_public_prefixes(monkeypatch: pytest.MonkeyPatch, prefixes: tuple[str, ...]) -> None:
    monkeypatch.setattr(
        startup, "access_control_settings", lambda: SimpleNamespace(always_public_path_prefixes=prefixes)
    )


def _meta(path: str, methods: tuple[str, ...], authed: bool, mounted: bool = False, pre_auth: bool = False):
    return SimpleNamespace(
        path=path, methods=methods, authed=authed, public=not authed, mounted=mounted, pre_auth=pre_auth
    )


async def test_check_always_public_routes_raises_on_authed_offender(monkeypatch: pytest.MonkeyPatch) -> None:
    # A route under an operator's always-public prefix that declares authed=True is a
    # credential-front-door contradiction: the boot must REFUSE, naming the path.
    _bind_public_check(monkeypatch, [_meta("/portal/form", ("POST",), True)])
    with pytest.raises(AccessControlStartError, match="/portal/form"):
        await check_always_public_routes()


async def test_check_always_public_routes_refuses_pre_auth_on_an_authenticated_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Registration refuses ``pre_auth=True`` on an authenticated route; the audit asserts
    # nothing inconsistent reached the registry by any path.
    _bind_public_check(monkeypatch, [_meta("/api/entry/exchange", ("POST",), True, pre_auth=True)])
    with pytest.raises(AccessControlStartError) as exc:
        await check_always_public_routes()
    assert str(exc.value) == (
        "access_control: routes declare pre_auth=True but are authenticated — a pre-auth surface "
        "must be public: ['/api/entry/exchange']"
    )


async def test_check_always_public_routes_passes_and_logs_the_pre_auth_surface(
    monkeypatch: pytest.MonkeyPatch, caplog
) -> None:
    # A public route under the operator prefix and a route declaring ``pre_auth`` both pass
    # and are enumerated in the single info line, so the surface whose presented
    # credentials are never verified stays visible at boot.
    _bind_public_check(
        monkeypatch,
        [_meta("/portal/form", ("GET",), False), _meta("/api/login/methods", ("GET",), False, pre_auth=True)],
    )
    with caplog.at_level("INFO"):
        await check_always_public_routes()  # no raise
    assert "pre-auth routes (no auth): GET /api/login/methods, GET /portal/form" in caplog.text


@pytest.mark.usefixtures("route_registry_restored")
async def test_a_corrected_reload_passes_the_pre_auth_check_after_a_refused_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tai42_skeleton.app.route_registry.registry import route_registry

    _bind_public_prefixes(monkeypatch, ("/portal",))
    commit_generation(route_registry, ProbeRoute("/api/kept"))
    stage_generation(route_registry, ProbeRoute("/api/kept"), ProbeRoute("/portal/form"))
    try:
        with pytest.raises(AccessControlStartError, match="/portal/form"):
            await check_always_public_routes()
    finally:
        route_registry.abort_staging()
    stage_generation(route_registry, ProbeRoute("/api/kept"))
    try:
        await check_always_public_routes()
    finally:
        route_registry.abort_staging()


async def test_check_always_public_routes_ignores_routes_outside_the_surface(monkeypatch: pytest.MonkeyPatch) -> None:
    # A route neither under an operator prefix nor declaring ``pre_auth`` is ignored
    # entirely — authed=True is legal there — so the check neither raises nor enumerates it.
    _bind_public_check(monkeypatch, [_meta("/api/tools/run", ("POST",), True)])
    await check_always_public_routes()  # no raise: the route is not on the pre-auth surface


# -- SPA-shell public fallback boot audit ------------------------------------


def _bind_spa_check(
    monkeypatch: pytest.MonkeyPatch,
    routes: list,
    *,
    derived: set[str],
    acknowledged: tuple[str, ...] = (),
    spa_shell_public: bool = True,
) -> None:
    """Point ``check_spa_shell_public`` at fixed route metadata as the generation being built + a fixed
    derived reserved set + fixed settings. The audit reads only ``.path``/``.methods``/``.authed`` per route."""
    import tai42_skeleton.access_control.verifier as verifier_module
    from tai42_skeleton.app.route_registry.registry import route_registry

    monkeypatch.setattr(route_registry, "pending_routes", lambda: routes)
    monkeypatch.setattr(verifier_module, "registered_reserved_get_paths", lambda _routes: frozenset(derived))
    monkeypatch.setattr(
        startup,
        "access_control_settings",
        lambda: SimpleNamespace(spa_shell_public=spa_shell_public, acknowledged_public_routes=acknowledged),
    )


async def test_spa_check_fails_on_unacknowledged_public_declaration(monkeypatch: pytest.MonkeyPatch) -> None:
    # An authed=False non-/api GET route not on the allowlist HALTS boot: a boot-log
    # flag is not a control — the reviewer must consciously acknowledge it.
    _bind_spa_check(monkeypatch, [_meta("/dashboard", ("GET",), False)], derived={"/dashboard"})
    with pytest.raises(AccessControlStartError, match="/dashboard"):
        await check_spa_shell_public()


async def test_spa_check_fails_when_the_shell_tier_would_serve_a_control_plane_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The terminal-deny confirmation asks the resolver's own SPA-shell tier about a GET probe
    # under each control-plane prefix: a tier that would serve the probe the public shell
    # fails the boot.
    import tai42_skeleton.access_control.verifier as verifier_module

    _bind_spa_check(monkeypatch, [_meta("/health", ("GET",), False)], derived={"/health"}, acknowledged=("/health",))
    monkeypatch.setattr(verifier_module, "spa_shell_fallback_admits", lambda path, method, settings: True)
    with pytest.raises(AccessControlStartError, match=r"control-plane probe '/api/__boot_probe__' is not excluded"):
        await check_spa_shell_public()


async def test_spa_check_passes_acknowledged_and_logs_surface(monkeypatch: pytest.MonkeyPatch, caplog) -> None:
    # Acknowledged public-by-declaration routes pass; the derived reserved set and the
    # acknowledged routes are both printed so the surface is reviewable at boot.
    _bind_spa_check(
        monkeypatch,
        [_meta("/health", ("GET",), False), _meta("/ready", ("GET",), False)],
        derived={"/health", "/ready"},
        acknowledged=("/health", "/ready"),
    )
    with caplog.at_level("INFO"):
        await check_spa_shell_public()  # no raise
    assert "SPA-shell public fallback ON" in caplog.text
    assert "/health" in caplog.text
    assert "/ready" in caplog.text
    assert "acknowledged public-by-declaration" in caplog.text


async def test_spa_check_fails_on_acknowledged_authed_route(monkeypatch: pytest.MonkeyPatch) -> None:
    # An acknowledged route is served public at runtime (the resolver grants it the public
    # resource id), so an authed=True declaration on the same route is a contradiction whose
    # gate the acknowledgment would silently strip. The boot refuses it rather than let the
    # operator believe the route is protected.
    _bind_spa_check(
        monkeypatch,
        [_meta("/health", ("GET",), True)],
        derived={"/health"},
        acknowledged=("/health",),
    )
    with pytest.raises(AccessControlStartError, match="acknowledged_public_routes names authed=True"):
        await check_spa_shell_public()


async def test_spa_check_fails_on_authed_route_invisible_to_derivation(monkeypatch: pytest.MonkeyPatch) -> None:
    # An authed=True non-/api GET route the fallback derivation cannot see would resolve
    # public via the shell — a contradiction the boot refuses.
    _bind_spa_check(monkeypatch, [_meta("/secretpage", ("GET",), True)], derived=set())
    with pytest.raises(AccessControlStartError, match="/secretpage"):
        await check_spa_shell_public()


async def test_spa_check_excludes_mounted_transport_surfaces(monkeypatch: pytest.MonkeyPatch) -> None:
    # A MOUNTED surface is authed, templated and non-/api — the exact shape the audit
    # refuses as invisible-to-the-derivation — but it is not the audit's subject: its mount
    # matches first and answers behind its own credential gate, so the shell tier can never
    # reach it. Refusing it here would halt every boot that mounts the sub-MCP router.
    _bind_spa_check(
        monkeypatch,
        [_meta("/app/{path:path}", ("GET",), True, mounted=True), _meta("/sse", ("GET",), True, mounted=True)],
        derived=set(),
    )
    await check_spa_shell_public()  # no raise


async def test_spa_check_excludes_api_and_mcp_routes(monkeypatch: pytest.MonkeyPatch, streamable_http_mounted) -> None:
    # Routes under a control-plane prefix (``/api`` and the mounted streamable-http transport
    # at ``/mcp``) — concrete AND templated — are excluded from the audit: the SPA catch-all
    # never matches them, so the shell tier can never reach them. None of these should halt
    # boot, even unacknowledged.
    _bind_spa_check(
        monkeypatch,
        [
            _meta("/api/tools", ("GET",), False),
            _meta("/mcp/x", ("GET",), False),
            _meta("/api/plugins/{name}/studio/{path:path}", ("GET",), False),
            _meta("/mcp/{tool}", ("GET",), True),
        ],
        derived=set(),
    )
    await check_spa_shell_public()  # no raise


@pytest.mark.parametrize(("entry", "prefix"), [("/api/secret", "/api"), ("/mcp/tool", "/mcp")])
async def test_spa_check_refuses_an_acknowledged_entry_under_the_control_plane(
    monkeypatch: pytest.MonkeyPatch, streamable_http_mounted, entry: str, prefix: str
) -> None:
    # An acknowledged PUBLIC control-plane route is a contradiction: the audit reads the
    # served control-plane prefixes and refuses the entry, naming it and its prefix.
    _bind_spa_check(monkeypatch, [], derived=set(), acknowledged=("/health", entry))
    with pytest.raises(AccessControlStartError) as exc:
        await check_spa_shell_public()
    assert str(exc.value) == (
        f"access_control: acknowledged_public_routes entry {entry!r} is under the control-plane prefix "
        f"{prefix!r} — an acknowledged PUBLIC control-plane route is a contradiction"
    )


async def test_spa_check_reads_the_recorded_streamable_path(monkeypatch: pytest.MonkeyPatch) -> None:
    # The control-plane prefixes come from the mount records: with the transport mounted at
    # ``/rpc`` an acknowledged ``/rpc/x`` is refused and ``/mcp/x`` is an ordinary entry.
    import tai42_skeleton.access_control.verifier as verifier_module
    from tai42_skeleton.app import serving_core
    from tai42_skeleton.app.route_registry import registry as registry_module

    registry = registry_module.RouteRegistry()
    for module in (serving_core, verifier_module, registry_module):
        monkeypatch.setattr(module, "route_registry", registry)
    serving_core.record_streamable_http_surface("/rpc", stateless=False)
    _bind_spa_check(monkeypatch, [], derived=set(), acknowledged=("/rpc/x",))
    with pytest.raises(AccessControlStartError, match="'/rpc/x' is under the control-plane prefix '/rpc'"):
        await check_spa_shell_public()
    _bind_spa_check(monkeypatch, [_meta("/mcp/x", ("GET",), False)], derived={"/mcp/x"}, acknowledged=("/mcp/x",))
    await check_spa_shell_public()  # no raise


async def test_spa_check_fails_on_templated_authed_route(monkeypatch: pytest.MonkeyPatch) -> None:
    # A TEMPLATED authed=True non-/api GET route is structurally not derivable into the
    # concrete reserved set: a concrete request matching its pattern with no route row
    # would be served the public shell. The exhaustive audit refuses to skip it and FAILS
    # the boot, forcing the author to /api-prefix it or acknowledge it.
    _bind_spa_check(monkeypatch, [_meta("/reports/{id}", ("GET",), True)], derived=set())
    with pytest.raises(AccessControlStartError, match=r"/reports/\{id\}"):
        await check_spa_shell_public()


async def test_spa_check_fails_on_unacknowledged_templated_public_route(monkeypatch: pytest.MonkeyPatch) -> None:
    # A TEMPLATED authed=False non-/api route (the webhook route, served POST and GET) is not
    # skipped: unacknowledged, it halts boot exactly like a concrete public-by-declaration
    # route, and it is audited on every method, not its GET alone.
    _bind_spa_check(monkeypatch, [_meta("/universal_webhook/{topic}", ("POST", "GET"), False)], derived=set())
    with pytest.raises(AccessControlStartError, match=r"/universal_webhook/\{topic\}"):
        await check_spa_shell_public()


async def test_spa_check_passes_acknowledged_templated_route(monkeypatch: pytest.MonkeyPatch, caplog) -> None:
    # Acknowledged by its REGISTERED template string, the same templated public route passes
    # CONSCIOUSLY and is printed in the acknowledged surface line.
    _bind_spa_check(
        monkeypatch,
        [_meta("/universal_webhook/{topic}", ("POST", "GET"), False), _meta("/{spa_path:path}", ("GET",), False)],
        derived=set(),
        acknowledged=("/universal_webhook/{topic}", "/{spa_path:path}"),
    )
    with caplog.at_level("INFO"):
        await check_spa_shell_public()  # no raise
    assert "/universal_webhook/{topic}" in caplog.text
    assert "/{spa_path:path}" in caplog.text


async def test_spa_check_fails_on_unacknowledged_post_only_public_route(monkeypatch: pytest.MonkeyPatch) -> None:
    # A POST-only authed=False non-/api route serves NO GET. The audit covers every method: an
    # unacknowledged public POST route halts boot the same conscious-review step the GET routes
    # require, which is what keeps the boot gate from weakening when the declared-public tier
    # opens public POST routes.
    _bind_spa_check(monkeypatch, [_meta("/inbound", ("POST",), False)], derived=set())
    with pytest.raises(AccessControlStartError, match="/inbound"):
        await check_spa_shell_public()


async def test_spa_check_passes_acknowledged_post_only_route(monkeypatch: pytest.MonkeyPatch) -> None:
    # The same POST-only public route, acknowledged by its registered template, passes boot.
    _bind_spa_check(monkeypatch, [_meta("/inbound", ("POST",), False)], derived=set(), acknowledged=("/inbound",))
    await check_spa_shell_public()  # no raise


async def test_spa_check_passes_a_post_only_authed_route(monkeypatch: pytest.MonkeyPatch) -> None:
    # A POST-only authed=True non-/api route serves no GET, so the GET-only shell fallback can
    # never reach it; the declared-protection tier protects it at runtime. The audit does not
    # fail it (the invisible-to-the-derivation bucket guards the GET-only shell fallback alone).
    _bind_spa_check(monkeypatch, [_meta("/inbound", ("POST",), True)], derived=set())
    await check_spa_shell_public()  # no raise


@pytest.fixture
def whole_package_building(monkeypatch: pytest.MonkeyPatch) -> None:
    """Import the whole router package offline; the audits judge every route it recorded as the generation built."""
    from tai42_skeleton.app.route_registry.registry import route_registry
    from tai42_skeleton.app.route_registry.scan import load_all_routes

    load_all_routes()
    monkeypatch.setattr(route_registry, "pending_routes", route_registry.routes)


async def test_spa_check_passes_on_offline_whole_package_surface(whole_package_building: None) -> None:
    # EARLY-WARNING over the WHOLE package, not just a started deployment's effective router
    # set. The boot audit judges the generation a STARTED process builds — its manifest's
    # effective router set — so a misconfigured TURNED-OFF route (an authed=False non-/api GET
    # that is not acknowledged) escapes it and only trips the boot once turned on. Here the
    # whole ``tai42_skeleton.routers`` package is imported OFFLINE under the no-op spec harness,
    # where routes are INSPECTED, never served, and handed to the audit as the generation being
    # built. Running the REAL classifier — ``check_spa_shell_public`` reused verbatim so this can
    # never drift from the boot rules — with the DEFAULT acknowledged-public settings must place
    # every whole-package non-/api/non-/mcp GET route in a valid spa-shell bucket
    # (acknowledged-public, or authed-and-derived-reserved). A misconfigured OFF route would FAIL
    # here even though the effective-only boot audit would not see it.
    reset_all_settings()  # DEFAULT acknowledged-public settings — no env override
    await check_spa_shell_public()  # no raise: every whole-package GET route buckets cleanly


async def test_spa_check_refuses_the_authorization_server_document_unacknowledged(
    monkeypatch: pytest.MonkeyPatch, whole_package_building: None
) -> None:
    path = "/.well-known/oauth-authorization-server"
    reset_all_settings()
    settings = startup.access_control_settings()
    others = tuple(entry for entry in settings.acknowledged_public_routes if entry != path)
    replaced = settings.model_copy(update={"acknowledged_public_routes": others})
    monkeypatch.setattr(startup, "access_control_settings", lambda: replaced)
    with pytest.raises(AccessControlStartError, match=path):
        await check_spa_shell_public()


async def test_spa_check_passes_with_the_published_surface_no_route_of_it(whole_package_building: None) -> None:
    # The published surface answers its hosts outside the route table, so the audit has nothing of it to judge.
    from tai42_skeleton.app.route_registry.registry import route_registry
    from tai42_skeleton.publications import surface

    reset_all_settings()
    await check_spa_shell_public()
    assert not [route.path for route in route_registry.pending_routes() if surface._RESERVED_PREFIX in route.path]


# -- fenced-route resolvability boot guarantee -------------------------------


async def test_check_fenced_routes_resolvable_passes_on_real_surface(whole_package_building: None) -> None:
    # Every registered fenced/secret route resolves back to itself through the gate's
    # resolver, so the real surface passes the boot guarantee.
    await check_fenced_routes_resolvable()


async def test_check_fenced_routes_resolvable_raises_when_a_fence_does_not_resolve(
    monkeypatch: pytest.MonkeyPatch, whole_package_building: None
) -> None:
    # If a REGISTERED fenced/secret route fails to resolve, the fence would silently fail
    # open — the boot must refuse. Force the resolver to miss on one real fenced route.
    from tai42_skeleton.access_control import role_gate
    from tai42_skeleton.app.route_registry.registry import route_registry

    target = next(m for m in route_registry.pending_routes() if m.action in ("fenced", "secret"))
    original = role_gate.RouteIndex.resolve_handler

    def _fake_resolve(index, path, method):
        if path == target.path:
            return None
        return original(index, path, method)

    monkeypatch.setattr(role_gate.RouteIndex, "resolve_handler", _fake_resolve)
    with pytest.raises(AccessControlStartError, match="fail open"):
        await check_fenced_routes_resolvable()


def _record_unresolvable_routes() -> None:
    """Record into the generation being built one fenced and one raw-path route that do not resolve to themselves.

    Each is shadowed by a same-owner sibling of the same shape registered before it.
    """
    from tai42_skeleton.app.route_registry.registry import route_registry

    record_route(route_registry, ProbeRoute("/probe-fence/{a}"))
    record_route(route_registry, ProbeRoute("/probe-fence/{b}", action="fenced"))
    record_route(route_registry, ProbeRoute("/probe-raw/{a}"))
    record_route(route_registry, ProbeRoute("/probe-raw/{key}"))
    route_registry.mark_raw_path_matched("/probe-raw/{key}")


_AUDITS = [
    pytest.param(check_fenced_routes_resolvable, "fail open", id="fenced"),
    pytest.param(check_raw_path_routes_resolvable, "do not resolve back to themselves", id="raw-path"),
]


@pytest.mark.parametrize(("audit", "refusal"), _AUDITS)
@pytest.mark.usefixtures("route_registry_restored")
async def test_the_audits_judge_the_routes_a_reload_adds_before_their_generation_commits(
    audit: Callable[[], Awaitable[None]], refusal: str
) -> None:
    from tai42_skeleton.app.route_registry.registry import route_registry

    commit_generation(route_registry)
    stage_generation(route_registry)
    _record_unresolvable_routes()
    try:
        with pytest.raises(AccessControlStartError, match=refusal):
            await audit()
    finally:
        route_registry.abort_staging()


@pytest.mark.parametrize(
    "audit", [check_fenced_routes_resolvable, check_raw_path_routes_resolvable], ids=["fenced", "raw-path"]
)
@pytest.mark.usefixtures("route_registry_restored")
async def test_the_audits_do_not_judge_a_route_the_reload_drops(audit: Callable[[], Awaitable[None]]) -> None:
    from tai42_skeleton.app.route_registry.registry import route_registry

    stage_generation(route_registry)
    _record_unresolvable_routes()
    route_registry.commit_staging()
    stage_generation(route_registry)
    try:
        await audit()
    finally:
        route_registry.abort_staging()


# -- raw-path-route resolvability boot guarantee -----------------------------


async def test_check_raw_path_routes_resolvable_passes_on_real_surface(whole_package_building: None) -> None:
    # Every raw-path-matched record door resolves back to itself under an encoded-slash
    # key, so the real surface passes the boot guarantee.
    await check_raw_path_routes_resolvable()


async def test_check_raw_path_routes_resolvable_raises_when_a_mark_is_missing(
    monkeypatch: pytest.MonkeyPatch, whole_package_building: None
) -> None:
    # A marked raw-path route the resolver refuses under an encoded slash would deny the
    # exact keys its door exists to serve. Simulate the miss by forcing the resolver to
    # deny (raise) on one real raw-path route; the boot must refuse.
    from tai42_skeleton.access_control import role_gate
    from tai42_skeleton.access_control.path_canon import MalformedPathError
    from tai42_skeleton.app.route_registry.registry import route_registry

    target = next(m for m in route_registry.pending_routes() if m.raw_path_matched)
    original = role_gate.RouteIndex.resolve_handler

    def _fake_resolve(index, path, method):
        if path.startswith(target.path.split("{", 1)[0]):
            raise MalformedPathError("simulated missing raw-path mark")
        return original(index, path, method)

    monkeypatch.setattr(role_gate.RouteIndex, "resolve_handler", _fake_resolve)
    with pytest.raises(AccessControlStartError, match="do not resolve back to themselves"):
        await check_raw_path_routes_resolvable()
