"""Role templates: the seeded jq through the REAL enforcer, seed idempotence,
``apply_role`` copy/upsert semantics, and the injected ``AccountsAdminServices``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.access_control.models import AccessPolicy
from tai42_contract.accounts import AccountsAdminServices
from tai42_contract.errors import CompletionOwedError
from tai42_contract.template import TemplatedText
from tai42_kit.access_control import registry
from tai42_kit.clients.testing import client_ctx_yielding
from tai42_kit.settings import reset_all_settings
from tai42_kit.time_testing import WAIT_TIMEOUT_S, poll_until
from tai42_kit.utils.data import run_jq_first
from tests._route_generations import ProbeRoute, commit_generation, stage_generation

import tai42_skeleton.versioning as versioning_module
import tai42_skeleton.versioning.backup as versioning_backup
from tai42_skeleton.access_control import api_key_lifecycle, policy_version
from tai42_skeleton.access_control.owed_completions import OwnedKeysNotRevokedError
from tai42_skeleton.access_control.policy_store import ac_policy_store
from tai42_skeleton.access_control.principal_lifecycle import (
    SkeletonAccountsAdminServices,
    create_principal,
    revoke_owned_keys,
)
from tai42_skeleton.access_control.role_surface import editor_jq, grantable_feature_tags, seed_default_roles, viewer_jq
from tai42_skeleton.access_control.roles import apply_role, role_store
from tai42_skeleton.access_control.store import access_control_store
from tai42_skeleton.operations import ConflictError
from tai42_skeleton.versioning.backup import import_versioned_documents

from .._fakes.configuration_race import Pause, lower_to_private, lowering_reads_the_configurations, race_lowering
from .._fakes.memory_versioned_store import MemoryVersionedStore
from .._fakes.no_identity_provider import NoIdentityProvider
from .._fakes.ownership_check import set_ownership_gate
from .._fakes.stored_file_ownership import (
    FailingHolds,
    HeldStoredFiles,
    install_stored_file_ownership,
    recorded_holds,
)
from ..versioning._backup_pg import FakeVersioningBackupConn, FakeVersioningBackupPg
from .conftest import FakeAccessControlPg, FakeRedis

# A NEUTRAL self-service route — NOT any one provider's path. It proves the
# editor/viewer carve-in is built from whatever route DECLARES ``self_service=True``,
# so the platform never names an implementation's route.
_NEUTRAL_SELF_SERVICE_PATH = "/api/auth/widgets/me/rotate"


@pytest.fixture
def neutral_self_service_route(monkeypatch):
    """Make the jq builders see one more neutral declared self-service route beside the registered ones."""
    import tai42_skeleton.access_control.role_surface as role_surface_module

    registered = role_surface_module.self_service_routes()
    monkeypatch.setattr(
        role_surface_module,
        "self_service_routes",
        lambda: [*registered, (_NEUTRAL_SELF_SERVICE_PATH, frozenset({"PUT"}))],
    )


@pytest.fixture
def mem() -> MemoryVersionedStore:
    return MemoryVersionedStore()


@pytest.fixture(autouse=True)
def _wire_versioned_store(monkeypatch, mem: MemoryVersionedStore) -> None:
    # role_store() and ac_policy_store() both build over versioned_store().
    monkeypatch.setattr(versioning_module, "versioned_store", lambda: mem)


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


def test_self_service_routes_reads_the_registry_flag(route_registry_restored):
    # ``self_service_routes`` derives the set from the route registry's ``self_service`` flag
    # exactly as ``grantable_feature_tags`` derives the grant map — a route declaring the flag
    # is in, with the methods it serves (GET implies HEAD); one that does not is not.
    import tai42_skeleton.access_control.role_surface as role_surface_module
    from tai42_skeleton.app.route_registry import route_registry

    commit_generation(
        route_registry,
        ProbeRoute(_NEUTRAL_SELF_SERVICE_PATH, methods=("PUT",), action="write", self_service=True),
        ProbeRoute("/api/auth/widgets/{id}", self_service=True),
        ProbeRoute("/api/auth/admin/thing", methods=("POST",), action="write"),
        ProbeRoute("/api/tools/run", methods=("POST",), action="write"),
    )
    assert role_surface_module.self_service_routes() == (
        ("/api/auth/widgets/me/rotate", frozenset({"PUT"})),
        ("/api/auth/widgets/{id}", frozenset({"GET", "HEAD"})),
    )


def test_the_grantable_tags_and_self_service_routes_follow_the_committed_generation(route_registry_restored):
    # A route a committed generation serves feeds the grant map and the ceilings; one a later
    # generation leaves out stops feeding them though the dedup map keeps it, and one recorded
    # in a generation still being built feeds them only once that generation commits.
    import tai42_skeleton.access_control.role_surface as role_surface_module
    from tai42_skeleton.app.route_registry import route_registry

    graded = ProbeRoute("/probe-graded", tags=("probe-graded",))
    own = ProbeRoute("/api/auth/probe-own", methods=("PUT",), action="write", self_service=True)
    commit_generation(route_registry, graded, own)
    assert "probe-graded" in grantable_feature_tags()
    assert ("/api/auth/probe-own", frozenset({"PUT"})) in role_surface_module.self_service_routes()

    commit_generation(route_registry)
    assert {"/probe-graded", "/api/auth/probe-own"} <= {meta.path for meta in route_registry.routes()}
    assert "probe-graded" not in grantable_feature_tags()
    assert ("/api/auth/probe-own", frozenset({"PUT"})) not in role_surface_module.self_service_routes()

    stage_generation(route_registry, graded, own)
    try:
        assert "probe-graded" not in grantable_feature_tags()
        assert "/api/auth/probe-own" not in editor_jq()
    finally:
        route_registry.abort_staging()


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
async def test_fenced_routes_denied_to_every_non_admin(mem: MemoryVersionedStore, path, method):
    from tai42_skeleton.access_control.role_gate import DenialCause

    await seed_default_roles()
    for role in ("editor", "viewer"):
        allowed, cause = await _level_allows(role, path, method)
        assert allowed is False
        assert cause is DenialCause.HARD_FENCE  # the fence, not a level-miss


async def test_admin_skips_the_per_tag_pass_and_reaches_fenced(
    mem: MemoryVersionedStore, pg: FakeAccessControlPg, redis
):
    from tai42_contract.access_control.models import AccessPolicy

    from tai42_skeleton.access_control.role_grants import role_level_decision

    await seed_default_roles()
    # An admin governing policy (allow_all → condition None, no role pointer) skips the
    # per-tag pass, so a fenced route is reached.
    admin = AccessPolicy(scopes=["*"], policy_data={})
    allowed, cause = await role_level_decision(admin, None, "/api/marketplace/install", "POST", 0)
    assert allowed is True
    assert cause is None


async def test_access_control_admin_secret_reads_are_not_grantable(mem: MemoryVersionedStore):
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


async def test_hooks_listing_is_grantable_to_editor_and_viewer(mem: MemoryVersionedStore):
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


async def test_tool_meta_listing_is_grantable_to_editor_and_viewer(mem: MemoryVersionedStore):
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


async def test_topic_verifier_binding_doors_are_admin_only(mem: MemoryVersionedStore):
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


async def test_config_env_read_and_write_both_admin_only(mem: MemoryVersionedStore):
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
async def test_unfenced_write_doors_are_grantable_to_editor(mem: MemoryVersionedStore, path, method):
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


async def test_the_mcp_tool_pick_write_is_refused_to_a_viewer_who_reads_the_advertised_tools(mem: MemoryVersionedStore):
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


async def test_supply_chain_read_routes_stay_grantable(mem: MemoryVersionedStore):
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


async def test_head_is_gated_exactly_as_the_get_it_mirrors(mem: MemoryVersionedStore):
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


async def test_supply_chain_tags_remain_grantable_feature_groups(mem: MemoryVersionedStore):
    from tai42_skeleton.access_control.role_surface import grantable_feature_tags

    # The tags of the un-fenced routes are grantable feature groups the seeded editor/viewer
    # maps cover.
    grantable = grantable_feature_tags()
    assert {"tool-runs", "sub-mcp", "manifest", "schedules", "extensions", "hooks"} <= grantable


# -- seed idempotence --------------------------------------------------------


async def test_seed_creates_three_roles(mem: MemoryVersionedStore):
    await seed_default_roles()
    names = {r["name"] for r in await role_store().list_roles()}
    assert names == {"admin", "editor", "viewer"}


async def test_reseed_does_not_overwrite_operator_edit(mem: MemoryVersionedStore):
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


async def test_apply_role_upserts_when_no_prior_policy(mem, pg: FakeAccessControlPg, redis):
    await seed_default_roles()
    await apply_role("owner-bob", "admin")  # no prior policy row → create path
    body = pg.policy_body("owner-bob")
    assert body is not None
    assert body["scopes"] == ["*"]
    assert body["condition"] is None


async def test_apply_role_copies_and_does_not_retroapply(mem, pg: FakeAccessControlPg, redis):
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


async def test_apply_role_preserves_disabled_marker(mem, pg: FakeAccessControlPg, redis):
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


async def test_apply_role_unknown_raises_keyerror(mem, pg: FakeAccessControlPg, redis):
    await seed_default_roles()
    with pytest.raises(KeyError, match="unknown role"):
        await apply_role("bob", "nope")


async def test_apply_role_normalizes_condition_dimension(mem, pg: FakeAccessControlPg, redis):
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


async def test_services_apply_role_bumps_version(mem, pg: FakeAccessControlPg, redis):
    await seed_default_roles()
    services = SkeletonAccountsAdminServices()
    await services.apply_role("bob", "viewer")
    assert pg.policy_body("bob")["condition"] == TemplatedText(content=viewer_jq()).model_dump()
    assert redis.policy_version() >= 1


@pytest.mark.parametrize(
    ("fail", "owed"),
    [
        ("bump", "its enforcement is not yet refreshed"),
        ("history", "its policy's version history is not yet written"),
    ],
)
async def test_services_apply_role_whose_completion_is_owed_raises_it_with_the_role_standing(
    mem, pg: FakeAccessControlPg, redis, monkeypatch, fail: str, owed: str
):
    await seed_default_roles()
    pg.add_policy("bob", scopes=["read"])

    async def down(*_args: object) -> None:
        raise ConnectionError("store down")

    if fail == "bump":
        monkeypatch.setattr(policy_version, "bump_policy_version", down)
    else:
        monkeypatch.setattr("tai42_skeleton.access_control.roles.ac_policy_store", lambda: SimpleNamespace(write=down))
    with pytest.raises(CompletionOwedError) as raised:
        await SkeletonAccountsAdminServices().apply_role("bob", "viewer")

    assert str(raised.value) == f"principal bob was given the role viewer; {owed}: store down"
    assert pg.policy_body("bob")["policy_data"]["role"] == "viewer"


async def test_services_set_user_disabled_flips_marker(mem, pg: FakeAccessControlPg, redis):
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


async def test_services_set_user_disabled_unknown_user_raises(mem, pg: FakeAccessControlPg, redis):
    services = SkeletonAccountsAdminServices()
    with pytest.raises(KeyError, match="unknown principal"):
        await services.set_user_disabled("ghost", True)


async def test_services_remove_policy_revokes_owned_keys(mem, pg: FakeAccessControlPg, provider, redis):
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


async def test_services_remove_policy_of_a_principal_owning_no_key_bumps_the_policy_version(
    mem, pg: FakeAccessControlPg, provider, redis
):
    pg.add_principal("bob")
    await access_control_store().create_policy("bob", [])
    before = redis.policy_version()
    await SkeletonAccountsAdminServices().remove_policy("bob")
    assert redis.policy_version() == before + 1


async def test_services_remove_policy_whose_owned_keys_revocation_fails_raises_it_and_does_not_bump(
    mem, pg: FakeAccessControlPg, provider, redis, monkeypatch
):
    import tai42_skeleton.access_control.principal_lifecycle as principal_lifecycle

    pg.add_principal("bob")
    await access_control_store().create_policy("bob", [])

    async def identity_provider_down(_user_id: str) -> None:
        raise RuntimeError("identity provider down")

    monkeypatch.setattr(principal_lifecycle, "revoke_owned_keys", identity_provider_down)
    before = redis.policy_version()
    with pytest.raises(OwnedKeysNotRevokedError) as raised:
        await SkeletonAccountsAdminServices().remove_policy("bob")

    assert raised.value.status == 503
    assert str(raised.value) == "principal bob was removed; its owned keys are not all revoked: identity provider down"
    assert isinstance(raised.value.__cause__, RuntimeError)
    assert redis.policy_version() == before
    assert pg.principal("bob") is None


async def test_revoke_owned_keys_revokes_every_key_the_principal_owns_and_no_other(
    mem, pg: FakeAccessControlPg, provider, redis
):
    pg.add_principal("bob")
    pg.add_principal("carol")
    await api_key_lifecycle.add_user_api_key("bob-key-1", "machine", ["*"], owner_user_id="bob")
    await api_key_lifecycle.add_user_api_key("bob-key-2", "machine", ["*"], owner_user_id="bob")
    await api_key_lifecycle.add_user_api_key("carol-key", "machine", ["*"], owner_user_id="carol")
    await revoke_owned_keys("bob")
    assert "bob-key-1" not in provider.identities
    assert "bob-key-2" not in provider.identities
    assert "carol-key" in provider.identities


async def test_services_remove_policy_unknown_user_raises(mem, pg: FakeAccessControlPg, provider, redis):
    services = SkeletonAccountsAdminServices()
    with pytest.raises(KeyError, match="unknown principal"):
        await services.remove_policy("ghost")


async def test_services_remove_policy_validator_only_deployment(mem, pg: FakeAccessControlPg, redis, monkeypatch):
    # On a validator-only deployment (no mint-capable provider) there are no api-keys to
    # own, so remove_policy skips the owned-key walk (which requires a mint provider)
    # and still deletes the principal's enforced policy and row instead of raising.
    registry.register_identity_provider("accounts", lambda _settings: NoIdentityProvider())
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
        reset_all_settings()


# -- wildcard write-side special-case (store) --------------------------------


async def test_wildcard_scope_writes_cleanly_via_apply(mem, pg: FakeAccessControlPg, redis):
    # The seeded admin role carries ["*"]; apply_role must write it despite "*" being
    # unrouted (the store's write-side wildcard special-case).
    await seed_default_roles()
    await apply_role("first-owner", "admin")
    assert pg.policy_body("first-owner")["scopes"] == ["*"]


# -- a stored template id a role's condition names ---------------------------

_ACL_LINE = "stored id 'jq/acl' at condition is not a stored template"
_NOT_EVERYONE = "role gated names file jq/acl, which is not shared with everyone"


def _share_acl(files: HeldStoredFiles, shared_with: list[str] | str | None) -> None:
    """Record ``jq/acl`` as its maker ``x``'s file, private (``None``) or shared with ``shared_with``."""
    if shared_with is None:
        files.own("jq/acl", "x")
    else:
        files.own("jq/acl", "x", visibility="shared", shared_with=shared_with)


@pytest.fixture
def backup_pg(monkeypatch) -> FakeVersioningBackupPg:
    fake = FakeVersioningBackupPg()

    monkeypatch.setattr(versioning_backup, "client_ctx", client_ctx_yielding(fake))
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
    backup_pg: FakeVersioningBackupPg, held_files: HeldStoredFiles
) -> None:
    bad_doc, bad_version = _role_row(1, "gated", {"id": "jq/acl"})
    good_doc, good_version = _role_row(2, "inline", {"content": "true"})
    report = await import_versioned_documents(
        {"documents": [bad_doc, good_doc], "versions": [bad_version, good_version]}
    )
    assert report.errors == [f"role 'gated': {_ACL_LINE}"]
    assert report.skipped == 1
    assert [d["name"] for d in backup_pg.documents] == ["inline"]

    _share_acl(held_files, "*")
    backup_pg.documents.clear()
    backup_pg.versions.clear()
    report = await import_versioned_documents({"documents": [bad_doc], "versions": [bad_version]})
    assert report.errors == []
    assert [d["name"] for d in backup_pg.documents] == ["gated"]


@pytest.mark.parametrize("shared_with", [None, ["alice"]])
async def test_a_restored_role_naming_a_file_not_shared_with_everyone_is_rejected_with_the_text(
    backup_pg: FakeVersioningBackupPg, held_files: HeldStoredFiles, shared_with: list[str] | None
) -> None:
    _share_acl(held_files, shared_with)
    bad_doc, bad_version = _role_row(1, "gated", {"id": "jq/acl"})
    good_doc, good_version = _role_row(2, "inline", {"content": "true"})
    report = await import_versioned_documents(
        {"documents": [bad_doc, good_doc], "versions": [bad_version, good_version]}
    )
    assert report.errors == [f"role 'gated': {_NOT_EVERYONE}"]
    assert report.skipped == 1
    assert [d["name"] for d in backup_pg.documents] == ["inline"]


async def test_a_restored_role_naming_a_file_shared_with_everyone_restores(
    backup_pg: FakeVersioningBackupPg, held_files: HeldStoredFiles
) -> None:
    _share_acl(held_files, "*")
    doc, version = _role_row(1, "gated", {"id": "jq/acl"})
    report = await import_versioned_documents({"documents": [doc], "versions": [version]})
    assert report.errors == []
    assert [d["name"] for d in backup_pg.documents] == ["gated"]
    assert held_files.records["jq/acl"].owner == "x"


async def _role_with_a_stored_condition_version(mem: MemoryVersionedStore, monkeypatch, name: str):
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
    mem: MemoryVersionedStore, pg: FakeAccessControlPg, redis, monkeypatch, held_files: HeldStoredFiles
) -> None:
    from tai42_skeleton.operations.errors import BadRequestError

    roles_ops = await _role_with_a_stored_condition_version(mem, monkeypatch, "ops")
    with pytest.raises(BadRequestError) as excinfo:
        await roles_ops.rollback_role("ops", 2)
    assert str(excinfo.value) == _ACL_LINE
    assert mem.docs[("role", "ops")]["active"] == 3

    _share_acl(held_files, "*")
    rolled = await roles_ops.rollback_role("ops", 2)
    assert rolled["condition"] == {"id": "jq/acl"}


@pytest.mark.parametrize("shared_with", [None, ["alice"]])
async def test_rollback_to_a_version_naming_a_file_not_shared_with_everyone_is_refused_until_shared(
    mem: MemoryVersionedStore,
    pg: FakeAccessControlPg,
    redis,
    monkeypatch,
    held_files: HeldStoredFiles,
    shared_with: list[str] | None,
) -> None:
    from tai42_skeleton.operations.errors import BadRequestError

    roles_ops = await _role_with_a_stored_condition_version(mem, monkeypatch, "gated")
    _share_acl(held_files, shared_with)
    with pytest.raises(BadRequestError) as excinfo:
        await roles_ops.rollback_role("gated", 2)
    assert str(excinfo.value) == _NOT_EVERYONE
    assert mem.docs[("role", "gated")]["active"] == 3

    _share_acl(held_files, "*")
    rolled = await roles_ops.rollback_role("gated", 2)
    assert rolled["condition"] == {"id": "jq/acl"}
    assert held_files.records["jq/acl"].owner == "x"


# -- a rollback and a restore raced by a lowering of the file they name -------------------------

_UNSHARE_REFUSED = "file jq/acl cannot be unshared — held by:"


@pytest.fixture
def lowering(monkeypatch: pytest.MonkeyPatch, pg: FakeAccessControlPg, held_files: HeldStoredFiles) -> Iterator[None]:
    with lowering_reads_the_configurations(monkeypatch):
        yield


async def _role_naming_the_file_at_version_2(mem: MemoryVersionedStore, monkeypatch, name: str):
    """Role ``name`` whose version 2 names ``jq/acl`` and whose active version names no file."""
    roles_ops = await _role_with_a_stored_condition_version(mem, monkeypatch, name)
    active = await role_store().get_active_body(name)
    await mem.save_version("role", name, {**active, "condition": None})
    return roles_ops


def _pause_at_rollback(monkeypatch: pytest.MonkeyPatch, mem: MemoryVersionedStore) -> Pause:
    pause = Pause()
    rollback = mem.rollback

    async def paused(*args: Any, **kwargs: Any) -> Any:
        await pause()
        return await rollback(*args, **kwargs)

    monkeypatch.setattr(mem, "rollback", paused)
    return pause


@pytest.mark.usefixtures("lowering")
async def test_a_lowering_raced_against_a_rollback_waits_for_its_commit_and_is_refused(
    mem: MemoryVersionedStore, redis, monkeypatch, held_files: HeldStoredFiles
) -> None:
    roles_ops = await _role_naming_the_file_at_version_2(mem, monkeypatch, "gated")
    _share_acl(held_files, "*")
    pause = _pause_at_rollback(monkeypatch, mem)

    race = await race_lowering(roles_ops.rollback_role("gated", 2), pause, held_files, "jq/acl")

    assert isinstance(race.lowered, ConflictError)
    assert str(race.lowered).startswith(_UNSHARE_REFUSED)
    assert (await role_store().get_active_body("gated"))["condition"] == {"id": "jq/acl"}
    assert held_files.records["jq/acl"].shared_with == "*"


@pytest.mark.usefixtures("lowering")
async def test_a_rollback_after_the_lowering_landed_is_refused(
    mem: MemoryVersionedStore, redis, monkeypatch, held_files: HeldStoredFiles
) -> None:
    from tai42_skeleton.operations.errors import BadRequestError

    roles_ops = await _role_naming_the_file_at_version_2(mem, monkeypatch, "gated")
    _share_acl(held_files, "*")
    await lower_to_private("jq/acl")

    with pytest.raises(BadRequestError) as refused:
        await roles_ops.rollback_role("gated", 2)

    assert str(refused.value) == _NOT_EVERYONE
    assert mem.docs[("role", "gated")]["active"] == 4


@pytest.mark.usefixtures("lowering")
async def test_a_rollback_whose_write_raises_lands_nothing_and_releases_the_file(
    mem: MemoryVersionedStore, redis, monkeypatch, held_files: HeldStoredFiles
) -> None:
    roles_ops = await _role_naming_the_file_at_version_2(mem, monkeypatch, "gated")
    _share_acl(held_files, "*")

    async def refuse(*_args: Any, **_kwargs: Any) -> Any:
        raise ConnectionError("the versioned store is down")

    monkeypatch.setattr(mem, "rollback", refuse)

    with pytest.raises(ConnectionError, match="is down"):
        await roles_ops.rollback_role("gated", 2)

    assert mem.docs[("role", "gated")]["active"] == 4
    await asyncio.wait_for(lower_to_private("jq/acl"), WAIT_TIMEOUT_S)
    assert held_files.records["jq/acl"].shared_with is None


class _RestoredRoles:
    """The roles the role referee reads: the active role documents a restore wrote to ``backup_pg``."""

    def __init__(self, backup_pg: FakeVersioningBackupPg) -> None:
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


class _CommitPausedPg(FakeVersioningBackupPg):
    """The restore's database, whose connection's exit — its commit — waits on ``pause``."""

    def __init__(self, pause: Pause) -> None:
        super().__init__()
        self._pause = pause

    def connection(self) -> FakeVersioningBackupConn:
        pause = self._pause

        class _Paused(FakeVersioningBackupConn):
            async def __aexit__(self, *exc: object) -> bool:
                await pause()
                return False

        return _Paused(self)


def _restored_roles_read(monkeypatch: pytest.MonkeyPatch, backup_pg: FakeVersioningBackupPg) -> None:
    import tai42_skeleton.access_control.roles as roles_module

    monkeypatch.setattr(roles_module, "role_store", lambda: _RestoredRoles(backup_pg))


@pytest.mark.usefixtures("lowering")
async def test_a_lowering_raced_against_a_restore_waits_for_its_commit_and_is_refused(
    monkeypatch: pytest.MonkeyPatch, held_files: HeldStoredFiles
) -> None:
    pause = Pause()
    paused_pg = _CommitPausedPg(pause)

    monkeypatch.setattr(versioning_backup, "client_ctx", client_ctx_yielding(paused_pg))
    _restored_roles_read(monkeypatch, paused_pg)
    _share_acl(held_files, "*")
    doc, version = _role_row(1, "gated", {"id": "jq/acl"})

    race = await race_lowering(
        import_versioned_documents({"documents": [doc], "versions": [version]}),
        pause,
        held_files,
        "jq/acl",
    )

    assert race.written.errors == []
    assert isinstance(race.lowered, ConflictError)
    assert str(race.lowered).startswith(_UNSHARE_REFUSED)
    assert held_files.records["jq/acl"].shared_with == "*"


async def test_a_restore_holds_every_file_its_roles_name_once_and_answers_each_role(
    monkeypatch: pytest.MonkeyPatch, backup_pg: FakeVersioningBackupPg, held_files: HeldStoredFiles
) -> None:
    _share_acl(held_files, "*")
    held_files.own("jq/two", "x")
    holds = recorded_holds(monkeypatch, held_files)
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


async def test_a_restore_that_writes_a_role_moves_the_policy_version_once_it_is_committed(
    redis: FakeRedis, backup_pg: FakeVersioningBackupPg, held_files: HeldStoredFiles
) -> None:
    first, first_version = _role_row(1, "wide", {"content": "true"})
    second, second_version = _role_row(2, "other", {"content": "true"})
    payload = {"documents": [first, second], "versions": [first_version, second_version]}
    before = redis.policy_version()

    await import_versioned_documents(payload)
    restored = redis.policy_version()
    assert restored == before + 1

    await import_versioned_documents(payload)
    await import_versioned_documents(payload, "overwrite")
    assert redis.policy_version() == restored

    first_version["body"] = first_version["body"] | {"scopes": ["read"]}
    await import_versioned_documents(payload, "overwrite")
    assert redis.policy_version() == restored + 1


async def test_a_restore_after_the_lowering_landed_rejects_the_role(
    monkeypatch: pytest.MonkeyPatch, backup_pg: FakeVersioningBackupPg, held_files: HeldStoredFiles
) -> None:
    _share_acl(held_files, "*")
    with lowering_reads_the_configurations(monkeypatch):
        await lower_to_private("jq/acl")
    doc, version = _role_row(1, "gated", {"id": "jq/acl"})

    report = await import_versioned_documents({"documents": [doc], "versions": [version]})

    assert report.errors == [f"role 'gated': {_NOT_EVERYONE}"]
    assert backup_pg.documents == []


# -- a role assignment holds the files of the condition it copies -------------------------------


class _RoleReads:
    """The role view whose ``get_active_body`` of role ``name`` runs ``on_read`` with its read count after reading."""

    def __init__(self, view: Any, name: str, on_read: Any) -> None:
        self._view = view
        self._name = name
        self._on_read = on_read
        self.reads = 0

    def __getattr__(self, attribute: str) -> Any:
        return getattr(self._view, attribute)

    async def get_active_body(self, name: str, *args: Any, **kwargs: Any) -> Any:
        body = await self._view.get_active_body(name, *args, **kwargs)
        if name == self._name:
            self.reads += 1
            await self._on_read(self.reads)
        return body


def _read_role_through(monkeypatch: pytest.MonkeyPatch, name: str, on_read: Any) -> _RoleReads:
    import tai42_skeleton.access_control.roles as roles_module

    reads = _RoleReads(roles_module.role_store(), name, on_read)
    monkeypatch.setattr(roles_module, "role_store", lambda: reads)
    return reads


async def _role_naming_the_file(mem: MemoryVersionedStore, monkeypatch, held_files: HeldStoredFiles, name: str):
    """Role ``name`` whose active version names ``jq/acl``, shared with everyone; version 1 names no file."""
    roles_ops = await _role_naming_the_file_at_version_2(mem, monkeypatch, name)
    _share_acl(held_files, "*")
    await roles_ops.rollback_role(name, 2)
    return roles_ops


def _pause_at_policy_write(monkeypatch: pytest.MonkeyPatch) -> Pause:
    from tai42_skeleton.access_control.principals_mixin import PrincipalGuard

    pause = Pause()
    write_policy = PrincipalGuard.write_policy

    async def paused(self: Any, user_id: str, body: dict[str, Any]) -> None:
        await pause()
        await write_policy(self, user_id, body)

    monkeypatch.setattr(PrincipalGuard, "write_policy", paused)
    return pause


@pytest.mark.usefixtures("lowering")
async def test_a_lowering_raced_against_an_assignment_waits_for_its_commit_and_is_refused_naming_the_principal(
    mem: MemoryVersionedStore, pg: FakeAccessControlPg, redis, monkeypatch, held_files: HeldStoredFiles
) -> None:
    await _role_naming_the_file(mem, monkeypatch, held_files, "gated")
    pause = _pause_at_policy_write(monkeypatch)

    race = await race_lowering(apply_role("bob", "gated"), pause, held_files, "jq/acl")

    assert isinstance(race.lowered, ConflictError)
    assert str(race.lowered).startswith(_UNSHARE_REFUSED)
    assert "- principal 'bob' names 'jq/acl' at condition" in str(race.lowered)
    assert pg.policy_body("bob")["condition"] == {"id": "jq/acl"}
    assert held_files.records["jq/acl"].shared_with == "*"


@pytest.mark.usefixtures("lowering")
async def test_an_assignment_whose_role_changed_after_its_first_read_copies_the_role_as_it_stands(
    mem: MemoryVersionedStore, pg: FakeAccessControlPg, redis, monkeypatch, held_files: HeldStoredFiles
) -> None:
    roles_ops = await _role_naming_the_file(mem, monkeypatch, held_files, "gated")
    v1 = (await role_store().get_version("gated", 1)).body
    pause = Pause()

    async def pause_at_the_first_read(read: int) -> None:
        if read == 1:
            await pause()

    _read_role_through(monkeypatch, "gated", pause_at_the_first_read)
    assigning = asyncio.ensure_future(apply_role("bob", "gated"))
    await asyncio.wait_for(pause.reached.wait(), WAIT_TIMEOUT_S)
    await roles_ops.rollback_role("gated", 1)
    await lower_to_private("jq/acl")
    pause.release()
    await assigning

    assert pg.policy_body("bob")["condition"] == v1["condition"]
    assert held_files.records["jq/acl"].shared_with is None


async def test_an_assignment_whose_two_reads_agree_holds_the_files_once_and_copies_the_role(
    mem: MemoryVersionedStore, pg: FakeAccessControlPg, redis, monkeypatch, held_files: HeldStoredFiles
) -> None:
    await _role_naming_the_file(mem, monkeypatch, held_files, "gated")
    holds = recorded_holds(monkeypatch, held_files)
    reads = _read_role_through(monkeypatch, "gated", lambda _read: asyncio.sleep(0))

    await apply_role("bob", "gated")

    assert holds == [["jq/acl"]]
    assert reads.reads == 2
    assert pg.policy_body("bob")["condition"] == {"id": "jq/acl"}
    assert not held_files._locks["jq/acl"].locked()


@pytest.mark.parametrize("gate", [True, False], ids=["gate-on", "gate-off"])
async def test_an_assignment_of_a_role_naming_a_private_file_holds_it_and_copies_it(
    mem: MemoryVersionedStore, pg: FakeAccessControlPg, redis, monkeypatch, held_files: HeldStoredFiles, gate: bool
) -> None:
    await _role_naming_the_file(mem, monkeypatch, held_files, "gated")
    _share_acl(held_files, None)
    set_ownership_gate(monkeypatch, enable=gate)
    holds = recorded_holds(monkeypatch, held_files)

    await apply_role("bob", "gated")

    assert holds == [["jq/acl"]]
    assert pg.policy_body("bob")["condition"] == {"id": "jq/acl"}
    assert held_files.records["jq/acl"].shared_with is None


async def test_an_assignment_of_a_role_naming_no_file_holds_nothing_and_reads_the_role_once(
    mem: MemoryVersionedStore, pg: FakeAccessControlPg, redis, monkeypatch, held_files: HeldStoredFiles
) -> None:
    await seed_default_roles()
    holds = recorded_holds(monkeypatch, held_files)
    reads = _read_role_through(monkeypatch, "editor", lambda _read: asyncio.sleep(0))

    await apply_role("bob", "editor")

    assert holds == []
    assert reads.reads == 1
    assert pg.policy_body("bob")["condition"] == {"content": editor_jq()}


async def test_an_assignment_whose_hold_fails_on_entry_writes_nothing(
    mem: MemoryVersionedStore, pg: FakeAccessControlPg, redis, monkeypatch, held_files: HeldStoredFiles
) -> None:
    await _role_naming_the_file(mem, monkeypatch, held_files, "gated")
    install_stored_file_ownership(monkeypatch, FailingHolds(held_files, "enter"))
    before = redis.policy_version()

    with pytest.raises(ConnectionError, match="is down"):
        await apply_role("bob", "gated")

    assert pg.policy_body("bob") is None
    assert redis.policy_version() == before


async def test_an_assignment_whose_hold_s_release_raises_after_its_commit_is_logged_and_its_history_written(
    mem: MemoryVersionedStore,
    pg: FakeAccessControlPg,
    redis,
    monkeypatch,
    held_files: HeldStoredFiles,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await _role_naming_the_file(mem, monkeypatch, held_files, "gated")
    install_stored_file_ownership(monkeypatch, FailingHolds(held_files, "exit"))
    before = redis.policy_version()

    await apply_role("bob", "gated")

    assert FailingHolds.EXIT_ERROR in caplog.text
    assert pg.policy_body("bob")["condition"] == {"id": "jq/acl"}
    assert await ac_policy_store().get_active_body("bob") == pg.policy_body("bob")
    assert redis.policy_version() == before + 1


async def test_an_assignment_cancelled_while_it_waits_for_the_hold_writes_nothing_and_releases_the_records(
    mem: MemoryVersionedStore, pg: FakeAccessControlPg, redis, monkeypatch, held_files: HeldStoredFiles
) -> None:
    await _role_naming_the_file(mem, monkeypatch, held_files, "gated")
    holding = held_files.held(["jq/acl"])
    await holding.__aenter__()
    assigning = asyncio.ensure_future(apply_role("bob", "gated"))
    await poll_until(lambda: held_files.waiting["jq/acl"] == 1)
    assigning.cancel()
    with pytest.raises(asyncio.CancelledError):
        await assigning
    await holding.__aexit__(None, None, None)

    assert pg.policy_body("bob") is None
    assert not held_files._locks["jq/acl"].locked()


async def test_an_assignment_whose_role_is_gone_at_its_second_read_raises_keyerror_and_writes_nothing(
    mem: MemoryVersionedStore, pg: FakeAccessControlPg, redis, monkeypatch, held_files: HeldStoredFiles
) -> None:
    from tai42_contract.versioning import DocumentNotFoundError

    await _role_naming_the_file(mem, monkeypatch, held_files, "gated")

    async def gone_at_the_second_read(read: int) -> None:
        if read == 2:
            raise DocumentNotFoundError("role", "gated")

    _read_role_through(monkeypatch, "gated", gone_at_the_second_read)

    with pytest.raises(KeyError, match="unknown role"):
        await apply_role("bob", "gated")

    assert pg.policy_body("bob") is None
    assert not held_files._locks["jq/acl"].locked()


# -- a principal's create: its row and its role in one guarded transaction ------------------------


async def _create_bob(role: str = "gated") -> dict[str, Any]:
    return await create_principal("bob", kind="human", display_name="bob", created_by=None, role=role)


def _nothing_written(pg: FakeAccessControlPg) -> bool:
    return pg.principal("bob") is None and pg.policy_body("bob") is None


async def test_a_create_lands_the_principal_and_its_role_and_bumps_once(
    mem: MemoryVersionedStore, pg: FakeAccessControlPg, redis: FakeRedis, monkeypatch, held_files: HeldStoredFiles
) -> None:
    await _role_naming_the_file(mem, monkeypatch, held_files, "gated")
    before = redis.policy_version()

    principal = await _create_bob()

    assert principal["user_id"] == "bob"
    assert pg.principal("bob") is not None
    assert pg.policy_body("bob")["condition"] == {"id": "jq/acl"}
    assert redis.policy_version() == before + 1
    assert not held_files._locks["jq/acl"].locked()


async def test_a_create_whose_hold_s_release_raises_after_its_commit_is_logged_and_the_principal_answered(
    mem: MemoryVersionedStore,
    pg: FakeAccessControlPg,
    redis: FakeRedis,
    monkeypatch,
    held_files: HeldStoredFiles,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await _role_naming_the_file(mem, monkeypatch, held_files, "gated")
    install_stored_file_ownership(monkeypatch, FailingHolds(held_files, "exit"))
    before = redis.policy_version()

    principal = await _create_bob()

    assert principal["user_id"] == "bob"
    assert FailingHolds.EXIT_ERROR in caplog.text
    assert pg.principal("bob") is not None
    assert pg.policy_body("bob") == {"scopes": ["*"], "policy_data": {"role": "gated"}, "condition": {"id": "jq/acl"}}
    assert redis.policy_version() == before + 1


async def test_a_create_whose_bump_raises_raises_its_owed_completion_with_both_rows_landed_and_the_file_released(
    mem: MemoryVersionedStore, pg: FakeAccessControlPg, redis: FakeRedis, monkeypatch, held_files: HeldStoredFiles
) -> None:
    await _role_naming_the_file(mem, monkeypatch, held_files, "gated")

    async def bump_fails() -> int | None:
        raise ConnectionError("the policy version could not be bumped")

    monkeypatch.setattr(policy_version, "bump_policy_version", bump_fails)

    with pytest.raises(CompletionOwedError) as raised:
        await _create_bob()

    assert str(raised.value) == (
        "principal bob was created with the role gated; its enforcement is not yet refreshed: "
        "the policy version could not be bumped"
    )
    assert pg.principal("bob") is not None
    assert pg.policy_body("bob")["condition"] == {"id": "jq/acl"}
    assert not held_files._locks["jq/acl"].locked()


async def test_a_create_whose_history_write_raises_raises_its_owed_completion_with_both_rows_landed_and_bumped(
    mem: MemoryVersionedStore, pg: FakeAccessControlPg, redis: FakeRedis, monkeypatch, held_files: HeldStoredFiles
) -> None:
    import tai42_skeleton.access_control.roles as roles_module

    await _role_naming_the_file(mem, monkeypatch, held_files, "gated")
    before = redis.policy_version()

    async def write_fails(_user_id: str, _body: dict[str, Any]) -> bool:
        raise ConnectionError("the versioned store is down")

    monkeypatch.setattr(roles_module, "ac_policy_store", lambda: SimpleNamespace(write=write_fails))

    with pytest.raises(CompletionOwedError) as raised:
        await _create_bob()

    assert str(raised.value) == (
        "principal bob was created with the role gated; its policy's version history is not yet written: "
        "the versioned store is down"
    )
    assert pg.principal("bob") is not None
    assert pg.policy_body("bob")["condition"] == {"id": "jq/acl"}
    assert redis.policy_version() == before + 1


async def test_a_create_of_an_existing_principal_id_raises_and_writes_no_policy_and_no_bump(
    mem: MemoryVersionedStore, pg: FakeAccessControlPg, redis: FakeRedis, monkeypatch, held_files: HeldStoredFiles
) -> None:
    await _role_naming_the_file(mem, monkeypatch, held_files, "gated")
    pg.add_principal("bob")
    before = redis.policy_version()

    with pytest.raises(ValueError, match=r"^principal already exists: 'bob'$"):
        await _create_bob()

    assert pg.policy_body("bob") is None
    assert redis.policy_version() == before
    assert not held_files._locks["jq/acl"].locked()


async def test_a_create_naming_an_unknown_role_raises_keyerror_and_writes_nothing(
    mem: MemoryVersionedStore, pg: FakeAccessControlPg, redis: FakeRedis
) -> None:
    before = redis.policy_version()

    with pytest.raises(KeyError, match="unknown role"):
        await _create_bob("ghost")

    assert _nothing_written(pg)
    assert redis.policy_version() == before


async def test_a_create_naming_a_role_with_no_condition_that_is_not_allow_all_raises_and_writes_nothing(
    mem: MemoryVersionedStore, pg: FakeAccessControlPg, redis: FakeRedis
) -> None:
    await mem.create(
        "role",
        "broken",
        {"name": "broken", "description": "x", "scopes": ["*"], "grants": {}, "condition": None, "allow_all": False},
    )

    with pytest.raises(ValueError, match="admin discriminator misreads"):
        await _create_bob("broken")

    assert _nothing_written(pg)


async def test_a_create_whose_hold_fails_on_entry_raises_and_writes_nothing(
    mem: MemoryVersionedStore, pg: FakeAccessControlPg, redis: FakeRedis, monkeypatch, held_files: HeldStoredFiles
) -> None:
    await _role_naming_the_file(mem, monkeypatch, held_files, "gated")
    install_stored_file_ownership(monkeypatch, FailingHolds(held_files, "enter"))
    before = redis.policy_version()

    with pytest.raises(ConnectionError, match=FailingHolds.ENTRY_ERROR):
        await _create_bob()

    assert _nothing_written(pg)
    assert redis.policy_version() == before


async def test_a_create_cancelled_while_it_waits_for_the_hold_writes_nothing_and_releases_the_records(
    mem: MemoryVersionedStore, pg: FakeAccessControlPg, redis: FakeRedis, monkeypatch, held_files: HeldStoredFiles
) -> None:
    await _role_naming_the_file(mem, monkeypatch, held_files, "gated")
    holding = held_files.held(["jq/acl"])
    await holding.__aenter__()
    creating = asyncio.ensure_future(_create_bob())
    await poll_until(lambda: held_files.waiting["jq/acl"] == 1)
    creating.cancel()
    with pytest.raises(asyncio.CancelledError):
        await creating
    await holding.__aexit__(None, None, None)

    assert _nothing_written(pg)
    assert not held_files._locks["jq/acl"].locked()


async def test_a_create_whose_role_was_rolled_back_after_its_first_read_copies_the_role_as_it_stands(
    mem: MemoryVersionedStore, pg: FakeAccessControlPg, redis: FakeRedis, monkeypatch, held_files: HeldStoredFiles
) -> None:
    roles_ops = await _role_naming_the_file(mem, monkeypatch, held_files, "gated")
    v1 = (await role_store().get_version("gated", 1)).body
    pause = Pause()

    async def pause_at_the_first_read(read: int) -> None:
        if read == 1:
            await pause()

    _read_role_through(monkeypatch, "gated", pause_at_the_first_read)
    creating = asyncio.ensure_future(_create_bob())
    await asyncio.wait_for(pause.reached.wait(), WAIT_TIMEOUT_S)
    await roles_ops.rollback_role("gated", 1)
    pause.release()
    await creating

    assert pg.principal("bob") is not None
    assert pg.policy_body("bob")["condition"] == v1["condition"]
