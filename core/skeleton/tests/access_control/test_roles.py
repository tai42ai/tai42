"""Role templates: the seeded jq through the REAL enforcer, seed idempotence,
``apply_role`` copy/upsert semantics, and the injected ``AccountsAdminServices``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Collection, Iterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.access_control.identity import ApiKeyIdentityProvider, AuthIdentity, IdentityProvider
from tai42_contract.access_control.models import AccessPolicy
from tai42_contract.accounts import AccountsAdminServices
from tai42_contract.template import TemplatedText
from tai42_kit.access_control import registry
from tai42_kit.settings import reset_all_settings
from tai42_kit.utils.data import run_jq_first

import tai42_skeleton.versioning as versioning_module
import tai42_skeleton.versioning.backup as versioning_backup
from tai42_skeleton.access_control import api_key_lifecycle, policy_version
from tai42_skeleton.access_control.roles import (
    SkeletonAccountsAdminServices,
    apply_role,
    editor_jq,
    grantable_feature_tags,
    role_store,
    seed_default_roles,
    viewer_jq,
)
from tai42_skeleton.access_control.store import access_control_store
from tai42_skeleton.operations import ConflictError
from tai42_skeleton.versioning.backup import import_versioned_documents

from .._fakes.configuration_race import Pause, lower_to_private, lowering_reads_the_configurations, race_lowering
from .._fakes.ownership_check import set_ownership_gate
from .._fakes.recording_storage import MappedStorage
from .._fakes.stored_file_ownership import HeldStoredFiles, install_held_stored_files
from ..versioning.test_backup import _FakeConn, _FakeVersioningBackupPg
from .conftest import FakeAccessControlPg, FakeRedis, make_client_ctx
from .test_policy_store import _MemStore

# A NEUTRAL self-service route — NOT any one provider's path. It proves the
# editor/viewer carve-in is built from whatever route DECLARES ``self_service=True``,
# so the platform never names an implementation's route.
_NEUTRAL_SELF_SERVICE_PATH = "/api/auth/widgets/me/rotate"


@pytest.fixture
def neutral_self_service_route(monkeypatch):
    """Make the jq builders see one more neutral declared self-service route beside the registered ones."""
    import tai42_skeleton.access_control.roles as roles_module

    registered = roles_module.self_service_routes()
    monkeypatch.setattr(
        roles_module,
        "self_service_routes",
        lambda: [*registered, (_NEUTRAL_SELF_SERVICE_PATH, frozenset({"PUT"}))],
    )


class _SpyProvider(ApiKeyIdentityProvider):
    def __init__(self) -> None:
        self.identities: dict[str, str] = {}

    async def validate_token(self, token: str):  # pragma: no cover - unused
        return None

    async def provision(self, user_id: str, description: str, *, owner_user_id: str | None = None) -> str:
        self.identities[user_id] = description
        return f"sk-{user_id}"

    async def revoke(self, user_id: str) -> bool:
        return self.identities.pop(user_id, None) is not None

    async def update_description(self, user_id: str, description: str) -> bool:  # pragma: no cover - unused
        return user_id in self.identities

    async def list_identities(self) -> list[tuple[str, str]]:
        return list(self.identities.items())


@pytest.fixture
def mem() -> _MemStore:
    return _MemStore()


@pytest.fixture(autouse=True)
def _wire_versioned_store(monkeypatch, mem: _MemStore) -> None:
    # role_store() and ac_policy_store() both build over versioned_store().
    monkeypatch.setattr(versioning_module, "versioned_store", lambda: mem)


@pytest.fixture
def provider() -> _SpyProvider:
    spy = _SpyProvider()
    registry._PROVIDERS._generation.committed()["redis"] = lambda _settings: spy
    return spy


@pytest.fixture
def redis_mgmt(monkeypatch) -> FakeRedis:
    fake = FakeRedis(strings={})
    monkeypatch.setattr(api_key_lifecycle, "client_ctx", make_client_ctx(fake))
    monkeypatch.setattr(policy_version, "client_ctx", make_client_ctx(fake))
    return fake


# -- seeded jq through the REAL enforcer -------------------------------------


async def _allows(jq: str, path: str, method: str) -> bool:
    ctx = {"request": {"path": path, "method": method}}
    return (await run_jq_first(jq, ctx)) is True


# The base-tier jq carries ONLY the control-plane ceiling (the /api/auth gate + its
# self-service carve-outs + the viewer read-only ceiling): the admin-only mutation fence
# is the route action-class and is enforced in code, so it is NOT in these strings. These
# matrices pin the base-tier ceiling; the fence + per-tag level are pinned separately
# through the shared per-tag decision below.
@pytest.mark.parametrize(
    ("path", "method", "allowed"),
    [
        ("/api/tools/run", "POST", True),  # outside /api/auth → allowed by the base tier
        ("/api/config/env", "GET", True),  # a non-/api/auth read — base tier allows (fence is code)
        ("/api/fleet/workers", "GET", True),
        ("/api/mcp-status/failed", "GET", True),
        ("/api/mcp-status/gh/reload", "POST", True),  # a non-/api/auth write — base tier allows
        ("/api/auth/api-keys", "POST", True),  # own keys carve-out
        ("/api/auth/api-keys/x", "DELETE", True),  # own keys carve-out
        ("/api/auth/claim-links", "POST", True),  # one-time claim-link creation carve-in
        ("/api/auth/tokens-payload", "GET", True),
        ("/api/auth/capabilities", "GET", True),
        ("/api/auth/me", "GET", True),  # capability projection carve-in
        ("/api/auth/scopes", "GET", True),  # read-only scopes listing
        ("/api/auth/scopes", "POST", False),  # scope ADMINISTRATION stays admin-only
        ("/api/auth/public-routes", "POST", False),  # admin area gated
        ("/api/auth/roles", "GET", False),  # the roles management surface is admin-only
        ("/api/auth/logout", "POST", True),
        (_NEUTRAL_SELF_SERVICE_PATH, "PUT", True),  # a registered provider's self-service route
        (_NEUTRAL_SELF_SERVICE_PATH, "POST", False),  # only the methods the route serves are carved in
    ],
)
async def test_editor_jq_matrix(neutral_self_service_route, path, method, allowed):
    assert await _allows(editor_jq(), path, method) is allowed


@pytest.mark.parametrize(
    ("path", "method", "allowed"),
    [
        ("/api/tools/run", "GET", True),  # read-only outside /api/auth
        ("/api/tools/run", "POST", False),  # state-changing outside self-service → read ceiling denies
        ("/api/config/env", "GET", True),  # a non-/api/auth read — base tier allows (fence is code)
        ("/api/fleet/workers", "GET", True),
        ("/api/mcp-status/failed", "GET", True),
        ("/api/mcp-status/gh/reload", "GET", True),  # a read is allowed by the viewer read ceiling
        ("/api/auth/api-keys", "POST", True),  # own keys carve-out
        # A POST claim-link fails conjunct 1's read-only test, so it passes ONLY because
        # the leg is in BOTH conjuncts — the both-conjuncts pin.
        ("/api/auth/claim-links", "POST", True),
        ("/api/auth/logout", "POST", True),
        (_NEUTRAL_SELF_SERVICE_PATH, "PUT", True),  # a registered provider's self-service route
        ("/api/auth/me", "GET", True),  # capability projection carve-in (read-only)
        ("/api/auth/me", "POST", False),  # only the read-only leg admits /me for a viewer
        ("/api/auth/scopes", "GET", True),
        ("/api/auth/scopes", "POST", False),
        ("/api/auth/public-routes", "GET", False),  # admin area gated even for reads
    ],
)
async def test_viewer_jq_matrix(neutral_self_service_route, path, method, allowed):
    assert await _allows(viewer_jq(), path, method) is allowed


async def test_self_service_carve_in_is_route_declared(neutral_self_service_route):
    # A declared self-service route is carved into both ceilings...
    assert _NEUTRAL_SELF_SERVICE_PATH in editor_jq()
    assert _NEUTRAL_SELF_SERVICE_PATH in viewer_jq()
    assert await _allows(editor_jq(), _NEUTRAL_SELF_SERVICE_PATH, "PUT") is True


def test_self_service_routes_reads_the_registry_flag(monkeypatch):
    # ``self_service_routes`` derives the set from the route registry's ``self_service`` flag
    # exactly as ``grantable_feature_tags`` derives the grant map — a route declaring the flag
    # is in, with the methods it serves (GET implies HEAD); one that does not is not.
    import tai42_skeleton.access_control.roles as roles_module
    import tai42_skeleton.app.route_registry as route_registry_module

    routes = [
        SimpleNamespace(path=_NEUTRAL_SELF_SERVICE_PATH, methods=("PUT",), self_service=True),
        SimpleNamespace(path="/api/auth/widgets/{id}", methods=("GET",), self_service=True),
        SimpleNamespace(path="/api/auth/admin/thing", methods=("POST",), self_service=False),
        SimpleNamespace(path="/api/tools/run", methods=("POST",), self_service=False),
    ]
    monkeypatch.setattr(route_registry_module, "load_all_routes", lambda: routes)
    assert roles_module.self_service_routes() == [
        ("/api/auth/widgets/me/rotate", frozenset({"PUT"})),
        ("/api/auth/widgets/{id}", frozenset({"GET", "HEAD"})),
    ]


async def test_no_self_service_route_without_a_declaring_route():
    # A route that declares nothing is carved in for no one: the control plane stays
    # admin-only but for the routes that declare themselves self-service.
    assert _NEUTRAL_SELF_SERVICE_PATH not in editor_jq()
    assert await _allows(editor_jq(), _NEUTRAL_SELF_SERVICE_PATH, "PUT") is False


# -- the admin-only fence is the route action-class, enforced in code --------

# These privileged mutations carry ``action=fenced``, so the per-tag decision denies
# them to every non-admin (editor + viewer) regardless of any granted level, while an
# admin (allow_all) governing policy skips the pass and reaches them: the admin-only
# mutation set (all four marketplace mutators, upgrade-all fenced no weaker than the
# per-plugin install it batches/backup/run-tool/tool+config+fleet reload/
# manifest-replace/failed-MCP re-probe/per-server deregister/env write).
_PRIVILEGED_MUTATIONS = [
    ("/api/marketplace/install", "POST"),
    ("/api/marketplace/uninstall", "POST"),
    ("/api/marketplace/update", "POST"),
    ("/api/marketplace/upgrade-all", "POST"),
    ("/api/backup/import", "POST"),
    ("/api/backup/export", "POST"),
    ("/api/run-tool", "POST"),
    ("/api/tools/reload", "POST"),
    ("/api/tools/remove", "POST"),
    ("/api/config/reload", "POST"),
    ("/api/fleet/reload-config", "POST"),
    ("/api/manifest/replace", "POST"),
    ("/api/mcp-status/reload-failed", "POST"),
    ("/api/mcp-status/gh/deregister", "POST"),
    ("/api/config/env", "POST"),  # write_env — rewrites arbitrary env + fleet reload
]


async def _level_allows(role_name: str, path: str, method: str) -> tuple[bool, object]:
    from tai42_contract.access_control.models import AccessPolicy

    from tai42_skeleton.access_control.role_grants import role_level_decision

    # A non-admin policy carries its base-tier condition, so ``is_admin_policy`` is False
    # (a scopes-only ["*"] with no condition would read as admin and skip the pass).
    base = {"editor": editor_jq(), "viewer": viewer_jq()}[role_name]
    policy = AccessPolicy(scopes=["*"], condition=TemplatedText(content=base), policy_data={"role": role_name})
    return await role_level_decision(policy, None, path, method, 0)


@pytest.mark.parametrize(("path", "method"), _PRIVILEGED_MUTATIONS)
async def test_fenced_routes_denied_to_every_non_admin(mem: _MemStore, path, method):
    from tai42_skeleton.access_control.role_gate import DenialCause

    await seed_default_roles()
    for role in ("editor", "viewer"):
        allowed, cause = await _level_allows(role, path, method)
        assert allowed is False
        assert cause is DenialCause.HARD_FENCE  # the fence, not a level-miss


async def test_admin_skips_the_per_tag_pass_and_reaches_fenced(mem: _MemStore, pg: FakeAccessControlPg, redis_mgmt):
    from tai42_contract.access_control.models import AccessPolicy

    from tai42_skeleton.access_control.role_grants import role_level_decision

    await seed_default_roles()
    # An admin governing policy (allow_all → condition None, no role pointer) skips the
    # per-tag pass, so a fenced route is reached.
    admin = AccessPolicy(scopes=["*"], policy_data={})
    allowed, cause = await role_level_decision(admin, None, "/api/marketplace/install", "POST", 0)
    assert allowed is True
    assert cause is None


async def test_access_control_admin_secret_reads_are_not_grantable(mem: _MemStore):
    from tai42_skeleton.access_control.role_gate import DenialCause

    await seed_default_roles()
    # The bulk-secret reads stay action=secret: denied to editor/viewer (hard fence), and no
    # granted level can open them. Two planes: the access-control-admin reads (raw jq + version
    # audit) and the two config bulk reads (settings==env==one admin-owned store).
    for path in (
        "/api/auth/roles",
        "/api/auth/roles/x/versions",
        "/api/auth/api-keys/u/policy/versions",
        "/api/config/env",
        "/api/config/settings-schema",
    ):
        for role in ("editor", "viewer"):
            allowed, cause = await _level_allows(role, path, "GET")
            assert allowed is False
            assert cause is DenialCause.HARD_FENCE


async def test_hooks_listing_is_grantable_to_editor_and_viewer(mem: _MemStore):
    from tai42_skeleton.access_control import role_grants as role_grants_module
    from tai42_skeleton.access_control.role_gate import reset_route_index

    # The hooks listing is action=read (editor/viewer-readable), so a seeded editor AND viewer
    # reach it. (The config env + settings-schema reads are action=secret — admin-only bulk
    # reads pinned in the secret-read test above.)
    role_grants_module.reset_role_grants_cache()
    reset_route_index()
    await seed_default_roles()
    for role in ("editor", "viewer"):
        allowed, _cause = await _level_allows(role, "/api/hooks", "GET")
        assert allowed is True, f"GET /api/hooks should be a grantable read for {role}"


async def test_tool_meta_listing_is_grantable_to_editor_and_viewer(mem: _MemStore):
    from tai42_skeleton.access_control import role_grants as role_grants_module
    from tai42_skeleton.access_control.role_gate import reset_route_index

    # The tool-meta overlay listing is action=read, coupled to the tools list: the tools page
    # reads it on mount, so every principal who can list tools must reach it too (editor AND
    # viewer) or hit a loud overlay-read error. (WRITE doors stay action=write — write-door test.)
    role_grants_module.reset_role_grants_cache()
    reset_route_index()
    await seed_default_roles()
    for role in ("editor", "viewer"):
        allowed, _cause = await _level_allows(role, "/api/tool-meta", "GET")
        assert allowed is True, f"GET /api/tool-meta should be a grantable read for {role}"


async def test_topic_verifier_binding_doors_are_admin_only(mem: _MemStore):
    from tai42_skeleton.access_control import role_grants as role_grants_module
    from tai42_skeleton.access_control.role_gate import DenialCause, reset_route_index, resolve_route_meta

    # A verifier binding is the only authentication a topic's public webhook ingress has,
    # and the namespace carries no owner. Bind REPLACES an existing lock, so both doors
    # decide the same state and both are fenced.
    role_grants_module.reset_role_grants_cache()
    reset_route_index()
    await seed_default_roles()
    for method in ("PUT", "DELETE"):
        meta = resolve_route_meta("/api/hooks/topics/events/verifier", method)
        assert meta is not None, f"{method} /api/hooks/topics/events/verifier did not resolve"
        assert meta.action == "fenced"
        for role in ("editor", "viewer"):
            allowed, cause = await _level_allows(role, "/api/hooks/topics/events/verifier", method)
            assert allowed is False, f"{method} on a topic verifier must be admin-only for {role}"
            assert cause is DenialCause.HARD_FENCE


async def test_config_env_read_and_write_both_admin_only(mem: _MemStore):
    from tai42_skeleton.access_control import role_grants as role_grants_module
    from tai42_skeleton.access_control.role_gate import DenialCause, reset_route_index

    role_grants_module.reset_role_grants_cache()
    reset_route_index()
    await seed_default_roles()
    # Both routes on /api/config/env are admin-only for editor AND viewer: POST (write_env) is
    # action=fenced, GET (read_env) is action=secret — settings==env==one admin-owned store. They
    # are distinct routes on the same path, both a HARD_FENCE deny to a non-admin.
    for role in ("editor", "viewer"):
        for method in ("POST", "GET"):
            allowed, cause = await _level_allows(role, "/api/config/env", method)
            assert allowed is False, f"{method} /api/config/env must be admin-only for {role}"
            assert cause is DenialCause.HARD_FENCE


# -- the un-fenced capability-supply-chain / arbitrary-execution / hooks doors ------

# Editor-reachable write doors: each is action=write, so a seeded editor (write on every
# grantable tag) reaches them.
_GRANTABLE_WRITE_DOORS = [
    ("/api/tool-runs", "POST"),
    ("/api/mcp-config", "POST"),
    ("/api/sub-mcp", "POST"),
    ("/api/sub-mcp/weather", "DELETE"),
    ("/api/schedules", "POST"),
    ("/api/mcp-status/gh/reload", "POST"),
    ("/api/mcp-config/entries/acme/tool-filter", "PUT"),
    ("/api/tools/shout/extensions", "POST"),
    ("/api/tool-meta/tools/shout", "PATCH"),
    ("/api/hooks", "POST"),
    ("/api/hooks/events-hook", "DELETE"),
]


@pytest.mark.parametrize(("path", "method"), _GRANTABLE_WRITE_DOORS)
async def test_unfenced_write_doors_are_grantable_to_editor(mem: _MemStore, path, method):
    from tai42_skeleton.access_control import role_grants as role_grants_module
    from tai42_skeleton.access_control.role_gate import reset_route_index, resolve_route_meta

    role_grants_module.reset_role_grants_cache()
    reset_route_index()
    await seed_default_roles()
    meta = resolve_route_meta(path, method)
    assert meta is not None, f"{method} {path} did not resolve"
    assert meta.action == "write"  # no fence — a grantable write
    allowed, _cause = await _level_allows("editor", path, method)
    assert allowed is True, f"{method} {path} should be grantable to a seeded editor"


async def test_the_mcp_tool_pick_write_is_refused_to_a_viewer_who_reads_the_advertised_tools(mem: _MemStore):
    from tai42_skeleton.access_control import role_grants as role_grants_module
    from tai42_skeleton.access_control.role_gate import reset_route_index, resolve_route_meta

    role_grants_module.reset_role_grants_cache()
    reset_route_index()
    await seed_default_roles()
    read = resolve_route_meta("/api/mcp-status/acme/advertised-tools", "GET")
    assert read is not None
    assert (read.path, read.methods, read.action) == ("/api/mcp-status/{title}/advertised-tools", ("GET",), "read")
    allowed, _cause = await _level_allows("viewer", "/api/mcp-status/acme/advertised-tools", "GET")
    assert allowed is True, "a viewer reads an MCP server's advertised tools"
    allowed, _cause = await _level_allows("viewer", "/api/mcp-config/entries/acme/tool-filter", "PUT")
    assert allowed is False, "a viewer must not write an MCP server's tool selection"


async def test_supply_chain_read_routes_stay_grantable(mem: _MemStore):
    from tai42_skeleton.access_control import role_grants as role_grants_module
    from tai42_skeleton.access_control.role_gate import reset_route_index

    # The read twins stay grantable too: a non-admin editor keeps reading runs, listing
    # sub-MCP mounts, listing schedules, reading MCP status, reading a tool's extensions, and
    # listing hooks + topic verifiers.
    role_grants_module.reset_role_grants_cache()
    reset_route_index()
    await seed_default_roles()
    for path, method in (
        ("/api/tool-runs/some-run-id", "GET"),  # get_run — a non-admin reads its own run
        ("/api/tool-runs", "GET"),  # list_tool_runs
        ("/api/sub-mcp", "GET"),  # list_sub_mcp
        ("/api/schedules", "GET"),  # list_schedules
        ("/api/mcp-status", "GET"),  # get_mcp_status
        ("/api/tools/shout/extensions", "GET"),  # get_tool_extensions
        ("/api/hooks", "GET"),  # list_hooks — now a grantable read
        ("/api/hooks/verifiers", "GET"),  # list_verifiers
    ):
        allowed, _cause = await _level_allows("editor", path, method)
        assert allowed is True, f"{method} {path} should be grantable via its read route"


async def test_head_is_gated_exactly_as_the_get_it_mirrors(mem: _MemStore):
    from tai42_skeleton.access_control import role_grants as role_grants_module
    from tai42_skeleton.access_control.role_gate import DenialCause, reset_route_index, resolve_route_meta

    # Starlette serves HEAD on every GET route through the SAME handler with the same side
    # effects, so a HEAD resolving to no route would skip the per-tag pass and the fence.
    role_grants_module.reset_role_grants_cache()
    reset_route_index()
    await seed_default_roles()
    # One path of each class the pass distinguishes.
    head_mirrored = ("/trigger/some-token", "/api/config/env", "/api/hooks")
    for path in head_mirrored:
        assert resolve_route_meta(path, "HEAD") is resolve_route_meta(path, "GET")
    for role in ("editor", "viewer"):
        for path in head_mirrored:
            assert await _level_allows(role, path, "HEAD") == await _level_allows(role, path, "GET")
    # Non-vacuous on the fence: the secret bulk read stays admin-only over HEAD.
    for role in ("editor", "viewer"):
        allowed, cause = await _level_allows(role, "/api/config/env", "HEAD")
        assert allowed is False
        assert cause is DenialCause.HARD_FENCE


async def test_supply_chain_tags_remain_grantable_feature_groups(mem: _MemStore):
    from tai42_skeleton.access_control.roles import grantable_feature_tags

    # The tags of the un-fenced routes are grantable feature groups the seeded editor/viewer
    # maps cover.
    grantable = grantable_feature_tags()
    assert {"tool-runs", "sub-mcp", "manifest", "schedules", "extensions", "hooks"} <= grantable


# -- seed idempotence --------------------------------------------------------


async def test_seed_creates_three_roles(mem: _MemStore):
    await seed_default_roles()
    names = {r["name"] for r in await role_store().list_roles()}
    assert names == {"admin", "editor", "viewer"}


async def test_reseed_does_not_overwrite_operator_edit(mem: _MemStore):
    await seed_default_roles()
    # An operator edits the editor template (a new active version).
    await mem.save_version(
        "role",
        "editor",
        {
            "scopes": ["*"],
            "condition": {"content": ".custom", "id": None, "kwargs": {}},
            "policy_data": {},
            "description": "edited",
        },
    )
    await seed_default_roles()  # re-seed must not clobber it
    body = await role_store().get_active_body("editor")
    assert body["condition"] == {"content": ".custom", "id": None, "kwargs": {}}


# -- apply_role copy + upsert semantics --------------------------------------


async def test_apply_role_upserts_when_no_prior_policy(mem, pg: FakeAccessControlPg, redis_mgmt):
    await seed_default_roles()
    await apply_role("owner-bob", "admin")  # no prior policy row → create path
    body = pg.policy_body("owner-bob")
    assert body is not None
    assert body["scopes"] == ["*"]
    assert body["condition"] is None


async def test_apply_role_copies_and_does_not_retroapply(mem, pg: FakeAccessControlPg, redis_mgmt):
    await seed_default_roles()
    await apply_role("bob", "editor")
    assert pg.policy_body("bob")["condition"] == TemplatedText(content=editor_jq()).model_dump()
    # Editing the template afterwards does NOT change bob's already-applied policy.
    await mem.save_version(
        "role",
        "editor",
        {
            "scopes": ["*"],
            "condition": {"content": ".changed", "id": None, "kwargs": {}},
            "policy_data": {},
            "description": "x",
        },
    )
    assert pg.policy_body("bob")["condition"] == TemplatedText(content=editor_jq()).model_dump()


async def test_apply_role_preserves_disabled_marker(mem, pg: FakeAccessControlPg, redis_mgmt):
    # A disabled (kill-switched) user that is then re-roled must KEEP the disabled marker:
    # apply_role writes only the scopes+condition dimension and never policy_data, so a
    # set_user_disabled followed by apply_role can never revive the killed keys (a
    # fail-OPEN on exactly the credentials the disable kills).
    await seed_default_roles()
    pg.add_policy("bob", scopes=["old"], policy_data={"disabled": True})
    await apply_role("bob", "editor")
    body = pg.policy_body("bob")
    assert body["policy_data"]["disabled"] is True  # the marker survived the re-role
    assert body["scopes"] == ["*"]  # scopes WERE updated
    assert body["condition"] == TemplatedText(content=editor_jq()).model_dump()  # condition WAS updated


async def test_apply_role_unknown_raises_keyerror(mem, pg: FakeAccessControlPg, redis_mgmt):
    await seed_default_roles()
    with pytest.raises(KeyError, match="unknown role"):
        await apply_role("bob", "nope")


async def test_apply_role_normalizes_condition_dimension(mem, pg: FakeAccessControlPg, redis_mgmt):
    await seed_default_roles()
    # A prior role leaves a condition; re-assigning admin (no condition) clears it.
    await apply_role("bob", "editor")
    assert pg.policy_body("bob")["condition"] == {"content": editor_jq()}
    await apply_role("bob", "admin")
    body = pg.policy_body("bob")
    assert body["condition"] is None


# -- SkeletonAccountsAdminServices -------------------------------------------


def test_services_satisfies_protocol():
    assert isinstance(SkeletonAccountsAdminServices(), AccountsAdminServices)


async def test_services_apply_role_bumps_version(mem, pg: FakeAccessControlPg, redis_mgmt):
    await seed_default_roles()
    services = SkeletonAccountsAdminServices()
    await services.apply_role("bob", "viewer")
    assert pg.policy_body("bob")["condition"] == TemplatedText(content=viewer_jq()).model_dump()
    assert int(redis_mgmt._strings["ac:policy_version"]) >= 1


async def test_services_set_user_disabled_flips_marker(mem, pg: FakeAccessControlPg, redis_mgmt):
    # The single writer flips BOTH homes: the authoritative principals column and the
    # policy_data['disabled'] enforcement projection.
    pg.add_principal("bob")
    pg.add_policy("bob", scopes=["a"])
    services = SkeletonAccountsAdminServices()
    await services.set_user_disabled("bob", True)
    assert pg.policy_body("bob")["policy_data"]["disabled"] is True
    assert pg.principal("bob")["disabled"] is True
    await services.set_user_disabled("bob", False)
    assert "disabled" not in pg.policy_body("bob")["policy_data"]
    assert pg.principal("bob")["disabled"] is False


async def test_services_set_user_disabled_unknown_user_raises(mem, pg: FakeAccessControlPg, redis_mgmt):
    services = SkeletonAccountsAdminServices()
    with pytest.raises(KeyError, match="unknown principal"):
        await services.set_user_disabled("ghost", True)


async def test_services_remove_policy_revokes_owned_keys(mem, pg: FakeAccessControlPg, provider, redis_mgmt):
    # Bob is a principal that owns an api key; removing Bob revokes the owned key and
    # deletes both his policy row and his principal row.
    pg.add_principal("bob")
    await access_control_store().create_policy("bob", [])
    await api_key_lifecycle.add_user_api_key("bob-key", "machine", ["*"], owner_user_id="bob")
    services = SkeletonAccountsAdminServices()
    await services.remove_policy("bob")
    assert "bob-key" not in provider.identities  # owned key revoked
    assert pg.policy("bob") is None
    assert pg.principal("bob") is None


async def test_services_remove_policy_unknown_user_raises(mem, pg: FakeAccessControlPg, provider, redis_mgmt):
    services = SkeletonAccountsAdminServices()
    with pytest.raises(KeyError, match="unknown principal"):
        await services.remove_policy("ghost")


async def test_services_remove_policy_validator_only_deployment(mem, pg: FakeAccessControlPg, redis_mgmt, monkeypatch):
    # On a validator-only deployment (no mint-capable provider) there are no api-keys to
    # own, so remove_policy skips the owned-key walk (which requires a mint provider)
    # and still deletes the principal's enforced policy and row instead of raising.
    class _Validator(IdentityProvider):
        async def validate_token(self, token: str) -> AuthIdentity | None:
            return None

    registry._PROVIDERS._generation.committed()["accounts"] = lambda _settings: _Validator()
    monkeypatch.setenv("ACCESS_CONTROL_AUTH_PROVIDERS", '["accounts"]')
    reset_all_settings()
    try:
        pg.add_principal("bob")
        await access_control_store().create_policy("bob", [])
        services = SkeletonAccountsAdminServices()
        await services.remove_policy("bob")
        assert pg.policy("bob") is None
        assert pg.principal("bob") is None
    finally:
        registry._PROVIDERS._generation.committed().pop("accounts", None)
        reset_all_settings()


# -- wildcard write-side special-case (store) --------------------------------


async def test_wildcard_scope_writes_cleanly_via_apply(mem, pg: FakeAccessControlPg, redis_mgmt):
    # The seeded admin role carries ["*"]; apply_role must write it despite "*" being
    # unrouted (the store's write-side wildcard special-case).
    await seed_default_roles()
    await apply_role("first-owner", "admin")
    assert pg.policy_body("first-owner")["scopes"] == ["*"]


# -- a stored template id a role's condition names ---------------------------

_ACL_LINE = "stored id 'jq/acl' at condition is not a stored template"
_NOT_EVERYONE = "role gated names file jq/acl, which is not shared with everyone"


@pytest.fixture
def acl_files(monkeypatch) -> HeldStoredFiles:
    """The stored files' records over an empty content store, access control on.

    ``jq/acl`` is no stored file until a test records it.
    """
    files = install_held_stored_files(monkeypatch, MappedStorage({}))
    set_ownership_gate(monkeypatch, enable=True)
    return files


def _share_acl(files: HeldStoredFiles, shared_with: list[str] | str | None) -> None:
    """Record ``jq/acl`` as its maker ``x``'s file, private (``None``) or shared with ``shared_with``."""
    if shared_with is None:
        files.own("jq/acl", "x")
    else:
        files.own("jq/acl", "x", visibility="shared", shared_with=shared_with)


@pytest.fixture
def backup_pg(monkeypatch) -> _FakeVersioningBackupPg:
    fake = _FakeVersioningBackupPg()

    @asynccontextmanager
    async def fake_client_ctx(client_cls, settings=None, **kwargs):
        yield fake

    monkeypatch.setattr(versioning_backup, "client_ctx", fake_client_ctx)
    return fake


def _role_row(doc_id: int, name: str, condition: dict) -> tuple[dict, dict]:
    body = {
        "name": name,
        "description": "",
        "base_tier": "viewer",
        "scopes": ["*"],
        "grants": {},
        "condition": condition,
    }
    document = {
        "id": doc_id,
        "kind": "role",
        "name": name,
        "active_version": 1,
        "is_active": True,
        "created_at": "2024-01-01T00:00:00+00:00",
        "ownership": None,
    }
    version = {
        "id": doc_id,
        "document_id": doc_id,
        "version": 1,
        "body": body,
        "tags": [],
        "created_at": "2024-01-01T00:00:00+00:00",
    }
    return document, version


async def test_a_restored_role_naming_an_id_the_store_lacks_is_skipped_and_reported(
    backup_pg: _FakeVersioningBackupPg, acl_files: HeldStoredFiles
) -> None:
    bad_doc, bad_version = _role_row(1, "gated", {"id": "jq/acl"})
    good_doc, good_version = _role_row(2, "inline", {"content": "true"})
    report = await import_versioned_documents(
        {"documents": [bad_doc, good_doc], "versions": [bad_version, good_version]}
    )
    assert report.errors == [f"role 'gated': {_ACL_LINE}"]
    assert report.skipped == 1
    assert [d["name"] for d in backup_pg.documents] == ["inline"]

    _share_acl(acl_files, "*")
    backup_pg.documents.clear()
    backup_pg.versions.clear()
    report = await import_versioned_documents({"documents": [bad_doc], "versions": [bad_version]})
    assert report.errors == []
    assert [d["name"] for d in backup_pg.documents] == ["gated"]


@pytest.mark.parametrize("shared_with", [None, ["alice"]])
async def test_a_restored_role_naming_a_file_not_shared_with_everyone_is_rejected_with_the_text(
    backup_pg: _FakeVersioningBackupPg, acl_files: HeldStoredFiles, shared_with: list[str] | None
) -> None:
    _share_acl(acl_files, shared_with)
    bad_doc, bad_version = _role_row(1, "gated", {"id": "jq/acl"})
    good_doc, good_version = _role_row(2, "inline", {"content": "true"})
    report = await import_versioned_documents(
        {"documents": [bad_doc, good_doc], "versions": [bad_version, good_version]}
    )
    assert report.errors == [f"role 'gated': {_NOT_EVERYONE}"]
    assert report.skipped == 1
    assert [d["name"] for d in backup_pg.documents] == ["inline"]


async def test_a_restored_role_naming_a_file_shared_with_everyone_restores(
    backup_pg: _FakeVersioningBackupPg, acl_files: HeldStoredFiles
) -> None:
    _share_acl(acl_files, "*")
    doc, version = _role_row(1, "gated", {"id": "jq/acl"})
    report = await import_versioned_documents({"documents": [doc], "versions": [version]})
    assert report.errors == []
    assert [d["name"] for d in backup_pg.documents] == ["gated"]
    assert acl_files.records["jq/acl"].owner == "x"


async def _role_with_a_stored_condition_version(mem: _MemStore, monkeypatch, name: str):
    """Role ``name`` at v3 whose v2 names ``jq/acl``, an administrator resolved; the roles operations module."""
    import tai42_skeleton.operations.roles as roles_ops
    from tai42_skeleton.operations._authority import Caller

    caller = Caller(caller_id="root", policy=AccessPolicy(scopes=["*"]), is_admin=True, owner_claim=None)

    async def _resolve():
        return caller

    monkeypatch.setattr(roles_ops, "resolve_caller", _resolve)
    await seed_default_roles()
    tag = sorted(grantable_feature_tags())[0]
    await roles_ops.create_role(name, "x", "editor", {tag: "read"})  # v1
    v1 = await role_store().get_active_body(name)
    await mem.save_version("role", name, {**v1, "condition": {"id": "jq/acl"}})  # v2
    await roles_ops.update_role(name, {tag: "write"}, None)  # v3
    return roles_ops


async def test_rollback_to_a_version_naming_an_id_the_store_lacks_is_refused(
    mem: _MemStore, pg: FakeAccessControlPg, redis_mgmt, monkeypatch, acl_files: HeldStoredFiles
) -> None:
    from tai42_skeleton.operations.errors import BadRequestError

    roles_ops = await _role_with_a_stored_condition_version(mem, monkeypatch, "ops")
    with pytest.raises(BadRequestError) as excinfo:
        await roles_ops.rollback_role("ops", 2)
    assert str(excinfo.value) == _ACL_LINE
    assert mem.docs[("role", "ops")]["active"] == 3

    _share_acl(acl_files, "*")
    rolled = await roles_ops.rollback_role("ops", 2)
    assert rolled["condition"] == {"id": "jq/acl"}


@pytest.mark.parametrize("shared_with", [None, ["alice"]])
async def test_rollback_to_a_version_naming_a_file_not_shared_with_everyone_is_refused_until_shared(
    mem: _MemStore,
    pg: FakeAccessControlPg,
    redis_mgmt,
    monkeypatch,
    acl_files: HeldStoredFiles,
    shared_with: list[str] | None,
) -> None:
    from tai42_skeleton.operations.errors import BadRequestError

    roles_ops = await _role_with_a_stored_condition_version(mem, monkeypatch, "gated")
    _share_acl(acl_files, shared_with)
    with pytest.raises(BadRequestError) as excinfo:
        await roles_ops.rollback_role("gated", 2)
    assert str(excinfo.value) == _NOT_EVERYONE
    assert mem.docs[("role", "gated")]["active"] == 3

    _share_acl(acl_files, "*")
    rolled = await roles_ops.rollback_role("gated", 2)
    assert rolled["condition"] == {"id": "jq/acl"}
    assert acl_files.records["jq/acl"].owner == "x"


# -- a rollback and a restore raced by a lowering of the file they name -------------------------

_UNSHARE_REFUSED = "file jq/acl cannot be unshared — held by:"


@pytest.fixture
def lowering(monkeypatch: pytest.MonkeyPatch, pg: FakeAccessControlPg, acl_files: HeldStoredFiles) -> Iterator[None]:
    with lowering_reads_the_configurations(monkeypatch):
        yield


async def _role_naming_the_file_at_version_2(mem: _MemStore, monkeypatch, name: str):
    """Role ``name`` whose version 2 names ``jq/acl`` and whose active version names no file."""
    roles_ops = await _role_with_a_stored_condition_version(mem, monkeypatch, name)
    active = await role_store().get_active_body(name)
    await mem.save_version("role", name, {**active, "condition": None})
    return roles_ops


def _pause_at_rollback(monkeypatch: pytest.MonkeyPatch, mem: _MemStore) -> Pause:
    pause = Pause()
    rollback = mem.rollback

    async def paused(*args: Any, **kwargs: Any) -> Any:
        await pause()
        return await rollback(*args, **kwargs)

    monkeypatch.setattr(mem, "rollback", paused)
    return pause


@pytest.mark.usefixtures("lowering")
async def test_a_lowering_raced_against_a_rollback_waits_for_its_commit_and_is_refused(
    mem: _MemStore, redis_mgmt, monkeypatch, acl_files: HeldStoredFiles
) -> None:
    roles_ops = await _role_naming_the_file_at_version_2(mem, monkeypatch, "gated")
    _share_acl(acl_files, "*")
    pause = _pause_at_rollback(monkeypatch, mem)

    race = await race_lowering(roles_ops.rollback_role("gated", 2), pause, lambda: lower_to_private("jq/acl"))

    assert race.lowering_waited
    assert isinstance(race.lowered, ConflictError)
    assert str(race.lowered).startswith(_UNSHARE_REFUSED)
    assert (await role_store().get_active_body("gated"))["condition"] == {"id": "jq/acl"}
    assert acl_files.records["jq/acl"].shared_with == "*"


@pytest.mark.usefixtures("lowering")
async def test_a_rollback_after_the_lowering_landed_is_refused(
    mem: _MemStore, redis_mgmt, monkeypatch, acl_files: HeldStoredFiles
) -> None:
    from tai42_skeleton.operations.errors import BadRequestError

    roles_ops = await _role_naming_the_file_at_version_2(mem, monkeypatch, "gated")
    _share_acl(acl_files, "*")
    await lower_to_private("jq/acl")

    with pytest.raises(BadRequestError) as refused:
        await roles_ops.rollback_role("gated", 2)

    assert str(refused.value) == _NOT_EVERYONE
    assert mem.docs[("role", "gated")]["active"] == 4


@pytest.mark.usefixtures("lowering")
async def test_a_rollback_whose_write_raises_lands_nothing_and_releases_the_file(
    mem: _MemStore, redis_mgmt, monkeypatch, acl_files: HeldStoredFiles
) -> None:
    roles_ops = await _role_naming_the_file_at_version_2(mem, monkeypatch, "gated")
    _share_acl(acl_files, "*")

    async def refuse(*_args: Any, **_kwargs: Any) -> Any:
        raise ConnectionError("the versioned store is down")

    monkeypatch.setattr(mem, "rollback", refuse)

    with pytest.raises(ConnectionError, match="is down"):
        await roles_ops.rollback_role("gated", 2)

    assert mem.docs[("role", "gated")]["active"] == 4
    await asyncio.wait_for(lower_to_private("jq/acl"), 5)
    assert acl_files.records["jq/acl"].shared_with is None


class _RestoredRoles:
    """The roles the role referee reads: the active role documents a restore wrote to ``backup_pg``."""

    def __init__(self, backup_pg: _FakeVersioningBackupPg) -> None:
        self._pg = backup_pg

    async def list_roles(self) -> list[dict[str, Any]]:
        roles: list[dict[str, Any]] = []
        for document in self._pg.documents:
            if document["kind"] != "role" or not document["is_active"]:
                continue
            body = next(
                v["body"]
                for v in self._pg.versions
                if v["document_id"] == document["id"] and v["version"] == document["active_version"]
            )
            roles.append({**body, "name": document["name"]})
        return roles


class _CommitPausedPg(_FakeVersioningBackupPg):
    """The restore's database, whose connection's exit — its commit — waits on ``pause``."""

    def __init__(self, pause: Pause) -> None:
        super().__init__()
        self._pause = pause

    def connection(self) -> _FakeConn:
        pause = self._pause

        class _Paused(_FakeConn):
            async def __aexit__(self, *exc: object) -> bool:
                await pause()
                return False

        return _Paused(self)


def _restored_roles_read(monkeypatch: pytest.MonkeyPatch, backup_pg: _FakeVersioningBackupPg) -> None:
    import tai42_skeleton.access_control.roles as roles_module

    monkeypatch.setattr(roles_module, "role_store", lambda: _RestoredRoles(backup_pg))


@pytest.mark.usefixtures("lowering")
async def test_a_lowering_raced_against_a_restore_waits_for_its_commit_and_is_refused(
    monkeypatch: pytest.MonkeyPatch, acl_files: HeldStoredFiles
) -> None:
    pause = Pause()
    paused_pg = _CommitPausedPg(pause)

    @asynccontextmanager
    async def fake_client_ctx(client_cls, settings=None, **kwargs):
        yield paused_pg

    monkeypatch.setattr(versioning_backup, "client_ctx", fake_client_ctx)
    _restored_roles_read(monkeypatch, paused_pg)
    _share_acl(acl_files, "*")
    doc, version = _role_row(1, "gated", {"id": "jq/acl"})

    race = await race_lowering(
        import_versioned_documents({"documents": [doc], "versions": [version]}),
        pause,
        lambda: lower_to_private("jq/acl"),
    )

    assert race.lowering_waited
    assert race.written.errors == []
    assert isinstance(race.lowered, ConflictError)
    assert str(race.lowered).startswith(_UNSHARE_REFUSED)
    assert acl_files.records["jq/acl"].shared_with == "*"


def _recorded_holds(monkeypatch: pytest.MonkeyPatch, files: HeldStoredFiles) -> list[list[str]]:
    holds: list[list[str]] = []
    held = files.held

    def recording(resource_ids: Collection[str]) -> Any:
        holds.append(sorted(resource_ids))
        return held(resource_ids)

    monkeypatch.setattr(files, "held", recording)
    return holds


async def test_a_restore_holds_every_file_its_roles_name_once_and_answers_each_role(
    monkeypatch: pytest.MonkeyPatch, backup_pg: _FakeVersioningBackupPg, acl_files: HeldStoredFiles
) -> None:
    _share_acl(acl_files, "*")
    acl_files.own("jq/two", "x")
    holds = _recorded_holds(monkeypatch, acl_files)
    gated_doc, gated_version = _role_row(1, "gated", {"id": "jq/acl"})
    private_doc, private_version = _role_row(2, "other", {"id": "jq/two"})
    inline_doc, inline_version = _role_row(3, "inline", {"content": "true"})

    report = await import_versioned_documents(
        {
            "documents": [gated_doc, private_doc, inline_doc],
            "versions": [gated_version, private_version, inline_version],
        }
    )

    assert holds == [["jq/acl", "jq/two"]]
    assert report.errors == ["role 'other': role other names file jq/two, which is not shared with everyone"]
    assert [d["name"] for d in backup_pg.documents] == ["gated", "inline"]


async def test_a_restore_after_the_lowering_landed_rejects_the_role(
    monkeypatch: pytest.MonkeyPatch, backup_pg: _FakeVersioningBackupPg, acl_files: HeldStoredFiles
) -> None:
    _share_acl(acl_files, "*")
    with lowering_reads_the_configurations(monkeypatch):
        await lower_to_private("jq/acl")
    doc, version = _role_row(1, "gated", {"id": "jq/acl"})

    report = await import_versioned_documents({"documents": [doc], "versions": [version]})

    assert report.errors == [f"role 'gated': {_NOT_EVERYONE}"]
    assert backup_pg.documents == []
