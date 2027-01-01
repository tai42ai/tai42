"""Role management: the admin-only CRUD/version ops, validate-before-persist, the
un-lockout guards, LIVE grant propagation + the version-keyed cache, keys-inherit-owner,
the audit trail, and the admin discriminator never routing through the policy condition.
"""

from __future__ import annotations

from contextlib import AsyncExitStack

import pytest
from tai42_contract.access_control import OWNER_USER_ID_CLAIM
from tai42_contract.access_control.models import AccessPolicy
from tai42_contract.template import TemplatedText

import tai42_skeleton.operations.roles as roles_ops
import tai42_skeleton.versioning as versioning_module
from tai42_skeleton.access_control import api_key_lifecycle, policy_version
from tai42_skeleton.access_control import role_grants as role_grants_module
from tai42_skeleton.access_control.policy_rows import ROLE_POINTER_KEY
from tai42_skeleton.access_control.role_apply import apply_role
from tai42_skeleton.access_control.role_gate import DenialCause, reset_route_index, resolve_route_meta
from tai42_skeleton.access_control.role_grants import resolve_role_grants
from tai42_skeleton.access_control.role_surface import (
    EDITOR_JQ,
    VIEWER_JQ,
    grantable_feature_tags,
    seed_default_roles,
    served_grants,
)
from tai42_skeleton.access_control.roles import StoredRole, role_store
from tai42_skeleton.app.route_registry.registry import route_registry
from tai42_skeleton.operations.errors import BadRequestError, ConflictError, ForbiddenError, NotFoundError

from .._fakes.memory_versioned_store import MemoryVersionedStore
from .._route_generations import ProbeRoute, commit_generation, record_route
from ._level_decision import level_decision
from .conftest import FakeAccessControlPg


@pytest.fixture
def mem() -> MemoryVersionedStore:
    return MemoryVersionedStore()


@pytest.fixture(autouse=True)
def _wire(monkeypatch, mem: MemoryVersionedStore) -> None:
    monkeypatch.setattr(versioning_module, "versioned_store", lambda: mem)
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", "secret")
    # A fresh grant cache + route index per test so a prior test's cache never leaks.
    role_grants_module.reset_role_grants_cache()
    reset_route_index()


def _admin_caller(monkeypatch) -> None:
    from tai42_skeleton.operations._authority import Caller

    caller = Caller(caller_id="root", policy=AccessPolicy(scopes=["*"]), is_admin=True, owner_claim=None)

    async def _resolve():
        return caller

    monkeypatch.setattr(roles_ops, "resolve_caller", _resolve)


def _nonadmin_caller(monkeypatch) -> None:
    from tai42_skeleton.operations._authority import Caller

    caller = Caller(caller_id="ed", policy=AccessPolicy(scopes=["*"]), is_admin=False, owner_claim=None)

    async def _resolve():
        return caller

    monkeypatch.setattr(roles_ops, "resolve_caller", _resolve)


def _grantable_tag() -> str:
    return sorted(grantable_feature_tags())[0]


# -- store CRUD round-trip ---------------------------------------------------


async def test_role_crud_with_the_gate_off_needs_no_gate_redis(mem, pg: FakeAccessControlPg, monkeypatch):
    # With access control off nothing reads the policy version, so a role write bumps
    # nothing and every role door works with no Redis configured for the gate.
    from tai42_kit.clients import client_ctx
    from tai42_kit.settings import reset_all_settings

    monkeypatch.setenv("ACCESS_CONTROL_ENABLE", "false")
    monkeypatch.delenv("ACCESS_CONTROL_REDIS_URL", raising=False)
    monkeypatch.delenv("TAI_DEFAULT_REDIS_URL", raising=False)
    # The real client factory, so a bump that reached for the gate's Redis would raise.
    monkeypatch.setattr(api_key_lifecycle, "client_ctx", client_ctx)
    monkeypatch.setattr(policy_version, "client_ctx", client_ctx)
    reset_all_settings()
    await seed_default_roles()
    tag = _grantable_tag()

    created = await roles_ops.create_role("ops", "ops role", "editor", {tag: "read"})
    assert created["grants"] == {tag: "read"}
    edited = await roles_ops.update_role("ops", {tag: "write"}, "edited")
    assert edited["grants"] == {tag: "write"}
    rolled = await roles_ops.rollback_role("ops", 1)
    assert rolled["grants"] == {tag: "read"}
    assert await roles_ops.delete_role("ops") == {"name": "ops", "deleted": True}


async def test_management_crud_roundtrip(mem, pg: FakeAccessControlPg, redis, monkeypatch):
    _admin_caller(monkeypatch)
    await seed_default_roles()
    tag = _grantable_tag()

    created = await roles_ops.create_role("ops", "ops role", "editor", {tag: "read"})
    assert created["name"] == "ops"
    assert created["grants"] == {tag: "read"}
    assert created["condition"] is not None
    assert created["allow_all"] is False

    names = {r["name"] for r in await role_store().list_roles()}
    assert names == {"admin", "editor", "viewer", "ops"}

    edited = await roles_ops.update_role("ops", {tag: "write"}, "edited")
    assert edited["grants"] == {tag: "write"}
    assert edited["description"] == "edited"

    history = await roles_ops.list_role_versions("ops")
    assert len(history["versions"]) == 2  # create + edit

    rolled = await roles_ops.rollback_role("ops", 1)
    assert rolled["grants"] == {tag: "read"}  # back to the create version

    deleted = await roles_ops.delete_role("ops")
    assert deleted == {"name": "ops", "deleted": True}
    assert "ops" not in {r["name"] for r in await role_store().list_roles()}


async def test_deleted_role_history_answers_its_audit(mem, pg, redis, monkeypatch):
    _admin_caller(monkeypatch)
    await seed_default_roles()
    tag = _grantable_tag()
    await roles_ops.create_role("ops", "ops role", "editor", {tag: "read"})
    await roles_ops.update_role("ops", {tag: "write"}, None)
    await roles_ops.delete_role("ops")

    history = await roles_ops.list_role_versions("ops")

    assert history["versions"] == []
    assert [entry["body"]["action"] for entry in history["audit"]] == ["create", "edit", "delete"]


async def test_history_of_a_name_never_used_404(mem, pg, redis, monkeypatch):
    _admin_caller(monkeypatch)
    await seed_default_roles()
    with pytest.raises(NotFoundError) as refused:
        await roles_ops.list_role_versions("nope")
    assert str(refused.value) == "unknown role: 'nope'"


async def test_create_duplicate_conflicts(mem, pg, redis, monkeypatch):
    _admin_caller(monkeypatch)
    await seed_default_roles()
    with pytest.raises(ConflictError):
        await roles_ops.create_role("editor", "dup", "editor", {})


async def test_edit_and_delete_unknown_404(mem, pg, redis, monkeypatch):
    _admin_caller(monkeypatch)
    await seed_default_roles()
    with pytest.raises(NotFoundError):
        await roles_ops.update_role("nope", {}, None)
    with pytest.raises(NotFoundError):
        await roles_ops.delete_role("nope")


# -- validate-before-persist -------------------------------------------------


async def test_create_rejects_nonexistent_or_fenced_tag(mem, pg, redis, monkeypatch):
    _admin_caller(monkeypatch)
    await seed_default_roles()
    with pytest.raises(BadRequestError):
        await roles_ops.create_role("ops", "x", "editor", {"does-not-exist": "read"})


async def test_create_rejects_bad_base_tier(mem, pg, redis, monkeypatch):
    _admin_caller(monkeypatch)
    await seed_default_roles()
    with pytest.raises(BadRequestError):
        await roles_ops.create_role("ops", "x", "admin", {})  # admin base is reserved
    with pytest.raises(BadRequestError):
        await roles_ops.create_role("ops", "x", "nonsense", {})


# -- reserved admin / block-downgrade ----------------------------------------


async def test_reserved_admin_cannot_be_created_edited_deleted(mem, pg, redis, monkeypatch):
    _admin_caller(monkeypatch)
    await seed_default_roles()
    with pytest.raises(ForbiddenError):
        await roles_ops.create_role("admin", "x", "editor", {})
    with pytest.raises(ForbiddenError):
        await roles_ops.update_role("admin", {_grantable_tag(): "read"}, None)
    with pytest.raises(ForbiddenError):
        await roles_ops.delete_role("admin")
    with pytest.raises(ForbiddenError):
        await roles_ops.rollback_role("admin", 1)


async def test_non_admin_caller_denied_every_mutation(mem, pg, redis, monkeypatch):
    _nonadmin_caller(monkeypatch)
    await seed_default_roles()
    with pytest.raises(ForbiddenError):
        await roles_ops.create_role("ops", "x", "editor", {})
    with pytest.raises(ForbiddenError):
        await roles_ops.update_role("editor", {}, None)
    with pytest.raises(ForbiddenError):
        await roles_ops.delete_role("editor")


# -- delete-of-assigned rejected --------------------------------------------


async def test_delete_of_assigned_role_rejected(mem, pg: FakeAccessControlPg, redis, monkeypatch):
    _admin_caller(monkeypatch)
    await seed_default_roles()
    await roles_ops.create_role("ops", "x", "editor", {})
    await apply_role("bob", "ops")  # bob now holds the LIVE pointer to "ops"
    with pytest.raises(ConflictError, match="assigned"):
        await roles_ops.delete_role("ops")


async def test_delete_role_counts_assignments_before_opening_the_tx(mem, pg, redis, monkeypatch):
    # The assigned-role guard reads a DIFFERENT store (access_control_store) that cannot ride
    # the versioned-store tx, so it MUST run before the transaction opens — inside it would
    # pin a SECOND pooled connection for the tx's whole duration (a pool-exhaustion deadlock
    # risk under concurrent deletes). Pin the ordering: the count precedes the tx.
    _admin_caller(monkeypatch)
    await seed_default_roles()
    await roles_ops.create_role("ops", "x", "editor", {})  # unassigned, so the delete proceeds

    events: list[str] = []
    orig_count = roles_ops.access_control_store().count_policies_with_role

    async def _spy_count(role_name, pointer_key):
        events.append("count")
        return await orig_count(role_name, pointer_key)

    class _Proxy:
        count_policies_with_role = staticmethod(_spy_count)

    monkeypatch.setattr(roles_ops, "access_control_store", lambda: _Proxy())

    orig_tx = mem.transaction
    monkeypatch.setattr(mem, "transaction", lambda: (events.append("tx-open"), orig_tx())[1])

    await roles_ops.delete_role("ops")
    # The cross-store count ran BEFORE the versioned-store transaction was opened.
    assert events == ["count", "tx-open"]
    assert "ops" not in {r["name"] for r in await role_store().list_roles()}


# -- multiple admins ---------------------------------------------------------


async def test_multiple_admins_and_admin_pointer_absent(mem, pg: FakeAccessControlPg, redis, monkeypatch):
    await seed_default_roles()
    await apply_role("alice", "admin")
    await apply_role("bob", "admin")
    for who in ("alice", "bob"):
        body = pg.policy_body(who)
        assert body["scopes"] == ["*"]
        assert body["condition"] is None
        assert ROLE_POINTER_KEY not in (body.get("policy_data") or {})  # admin carries no pointer


# -- the role pointer is its own dedicated policy_data field -----------------


def test_role_pointer_key_is_role():
    assert ROLE_POINTER_KEY == "role"


async def test_apply_role_refuses_conditionless_non_admin_role(mem, pg, redis, monkeypatch):
    # Fail-closed guard on the admin discriminator: a non-allow_all role with no base-tier
    # condition would assign a condition-free ["*"] policy that is_admin_policy misreads as
    # full admin. apply_role refuses it loudly rather than silently escalating.
    await mem.create(
        "role",
        "broken",
        {"name": "broken", "description": "x", "scopes": ["*"], "grants": {}, "condition": None, "allow_all": False},
    )
    with pytest.raises(ValueError, match="admin discriminator misreads"):
        await apply_role("bob", "broken")


async def test_editor_pointer_lives_in_policy_data(mem, pg, redis, monkeypatch):
    await seed_default_roles()
    await apply_role("bob", "editor")
    body = pg.policy_body("bob")
    assert body["policy_data"][ROLE_POINTER_KEY] == "editor"


# -- LIVE propagation + the version-keyed grant cache ------------------------


async def test_live_edit_propagates_via_version_keyed_cache(mem, pg, redis, monkeypatch):
    _admin_caller(monkeypatch)
    await seed_default_roles()
    tag = _grantable_tag()
    await roles_ops.create_role("ops", "x", "editor", {tag: "read"})

    grants_v1 = await resolve_role_grants("ops", 1)
    assert grants_v1[tag] == "read"

    await roles_ops.update_role("ops", {tag: "write"}, None)

    # A new version key sees the edited grants; the old version key still serves the
    # cached old grants (version-keyed cache bust).
    grants_v2 = await resolve_role_grants("ops", 2)
    assert grants_v2[tag] == "write"
    assert (await resolve_role_grants("ops", 1))[tag] == "read"


async def test_missing_role_denies_fail_closed(mem, pg, redis, monkeypatch):
    _admin_caller(monkeypatch)
    await seed_default_roles()
    # A policy pointing at a role that does not exist is denied on a grantable route.
    policy = AccessPolicy(
        scopes=["*"], condition=TemplatedText(content="true"), policy_data={ROLE_POINTER_KEY: "ghost"}
    )
    meta = _a_grantable_read_route()
    allowed, cause = await level_decision(policy, None, meta.path, "GET", 1)
    assert allowed is False
    assert cause is DenialCause.LEVEL_MISS
    # The dangling pointer is denied before the self-service rule is reached: a self-service
    # route is no exception to the fail-closed deny.
    assert await level_decision(policy, None, "/api/auth/logout", "POST", 1) == (
        False,
        DenialCause.LEVEL_MISS,
    )


# -- keys inherit the owner's role grant map ---------------------------------


def _a_grantable_read_route():
    from tai42_skeleton.access_control.role_gate import role_reach
    from tai42_skeleton.app.route_registry.scan import load_all_routes

    for meta in load_all_routes():
        if role_reach(meta) == "level" and meta.action == "read" and "GET" in meta.methods and "{" not in meta.path:
            return meta
    raise AssertionError("no concrete grantable GET route found")


def _a_grantable_write_route():
    from tai42_skeleton.access_control.role_gate import role_reach
    from tai42_skeleton.app.route_registry.scan import load_all_routes

    for meta in load_all_routes():
        if role_reach(meta) == "level" and meta.action == "write" and "{" not in meta.path:
            return meta
    raise AssertionError("no concrete grantable write route found")


async def test_owned_key_inherits_owner_role(mem, pg, redis, monkeypatch):
    _admin_caller(monkeypatch)
    await seed_default_roles()
    read_route = _a_grantable_read_route()
    # A viewer owner: read on every grantable tag. An owned key (no role of its own)
    # inherits the owner's viewer grant map.
    owner = AccessPolicy(
        scopes=["*"], condition=TemplatedText(content="viewerbase"), policy_data={ROLE_POINTER_KEY: "viewer"}
    )
    key = AccessPolicy(scopes=["*"], policy_data={OWNER_USER_ID_CLAIM: "owner1"})

    allowed, _ = await level_decision(key, owner, read_route.path, "GET", 1)
    assert allowed is True  # inherits the owner's viewer read grant

    # A fenced route stays admin-only even for the owned key.
    allowed, cause = await level_decision(key, owner, "/api/marketplace/install", "POST", 1)
    assert allowed is False
    assert cause is DenialCause.HARD_FENCE


async def test_owned_key_of_admin_owner_is_fence_exempt(mem, pg, redis, monkeypatch):
    await seed_default_roles()
    # The fence exemption follows the EFFECTIVE (owner-attenuated) admin verdict: an admin
    # owner's own condition-free ["*"] key is admin because the owner is, so it is
    # fence-exempt.
    owner = AccessPolicy(scopes=["*"], policy_data={})
    key = AccessPolicy(scopes=["*"], policy_data={OWNER_USER_ID_CLAIM: "owner1"})
    allowed, cause = await level_decision(key, owner, "/api/marketplace/install", "POST", 1)
    assert allowed is True
    assert cause is None


async def test_owned_wildcard_key_of_conditioned_owner_is_hard_fenced(mem, pg, redis, monkeypatch):
    await seed_default_roles()
    # A condition-free ["*"] key owned by a CONDITIONED (non-admin) owner inherits the
    # owner's jq base through the owner-condition conjunct — NOT admin, so a non-admin can
    # never delegate fence access by minting a broad owned key (the you-plus escalation).
    owner = AccessPolicy(scopes=["*"], condition=TemplatedText(content='.request.method == "GET"'), policy_data={})
    key = AccessPolicy(scopes=["*"], policy_data={OWNER_USER_ID_CLAIM: "owner1"})
    allowed, cause = await level_decision(key, owner, "/api/marketplace/install", "POST", 1)
    assert allowed is False
    assert cause is DenialCause.HARD_FENCE


async def test_admin_owned_scoped_key_cannot_reach_backup_import(mem, pg, redis):
    await seed_default_roles()
    # The common delegated-key shape (admin-owned, scoped) is hard-fenced at
    # ``/api/backup/import``, so the restore writers are reached only by an admin.
    owner = AccessPolicy(scopes=["*"], policy_data={})
    key = AccessPolicy(scopes=["backup"], policy_data={OWNER_USER_ID_CLAIM: "owner1"})
    allowed, cause = await level_decision(key, owner, "/api/backup/import", "POST", 1)
    assert allowed is False
    assert cause is DenialCause.HARD_FENCE


# -- the default roles' reach (structural) ------------------------------------


async def _served_map(role_name: str) -> dict[str, str]:
    """The grant map role ``role_name`` serves on the committed generation."""
    return served_grants(StoredRole(**await role_store().get_active_body(role_name)))


async def _listed_roles(monkeypatch) -> dict[str, dict]:
    """The roles the listing operation answers an administrator, by name."""
    from tai42_skeleton.operations.api_keys import capabilities

    monkeypatch.setattr(capabilities, "resolve_caller", roles_ops.resolve_caller)
    return {role["name"]: role for role in await capabilities.list_roles()}


async def test_the_seed_stores_no_map_for_editor_and_viewer(mem, pg, redis):
    await seed_default_roles()
    assert (await role_store().get_active_body("editor"))["grants"] is None
    assert (await role_store().get_active_body("viewer"))["grants"] is None
    admin = await role_store().get_active_body("admin")
    assert admin["allow_all"] is True
    assert admin["grants"] == {}


async def _stored_conditions() -> dict[str, dict | None]:
    """Each seeded role's stored condition, by role name."""
    return {name: (await role_store().get_active_body(name))["condition"] for name in ("admin", "editor", "viewer")}


async def test_the_seeded_ceilings_are_the_same_whatever_routes_are_served(
    route_registry_restored, pg, redis, monkeypatch
):
    own = ProbeRoute("/api/auth/widgets/me/rotate", methods=("PUT",), action="write", self_service=True)
    for routes in ((), (own,)):
        store = MemoryVersionedStore()
        monkeypatch.setattr(versioning_module, "versioned_store", lambda store=store: store)
        commit_generation(route_registry, *routes)
        await seed_default_roles()
        assert await _stored_conditions() == {
            "admin": None,
            "editor": {"content": EDITOR_JQ},
            "viewer": {"content": VIEWER_JQ},
        }


@pytest.mark.parametrize(("base_tier", "ceiling"), [("editor", EDITOR_JQ), ("viewer", VIEWER_JQ)])
async def test_a_role_keeps_its_tier_s_ceiling_through_every_edit(mem, pg, redis, monkeypatch, base_tier, ceiling):
    _admin_caller(monkeypatch)
    tag = _grantable_tag()
    await roles_ops.create_role("ops", "x", base_tier, {})
    assert (await role_store().get_active_body("ops"))["condition"] == {"content": ceiling}
    await roles_ops.update_role("ops", {tag: "read"}, "reworded")
    await roles_ops.modify_role_grants("ops", {tag: "write"}, [])
    body = await role_store().get_active_body("ops")
    assert body["grants"] == {tag: "write"}
    assert body["condition"] == {"content": ceiling}


async def test_a_role_without_a_map_serves_every_grantable_tag_at_its_tier_s_level(mem, pg, redis, monkeypatch):
    _admin_caller(monkeypatch)
    await seed_default_roles()
    grantable = grantable_feature_tags()
    assert grantable
    listed = await _listed_roles(monkeypatch)
    for name, level in (("editor", "write"), ("viewer", "read")):
        assert listed[name]["grants"] == dict.fromkeys(grantable, level)
        assert await resolve_role_grants(name, 1) == dict.fromkeys(grantable, level)
    assert listed["admin"]["grants"] == {}


# -- a role without a map of its own follows the served routes ----------------

_BASE_AREA = (ProbeRoute("/api/base", tags=("base",)),)
_NEW_AREA = (
    ProbeRoute("/api/added", tags=("added",)),
    ProbeRoute("/api/added", methods=("POST",), name="add", tags=("added",), action="write"),
)


def _holder(role_name: str) -> AccessPolicy:
    return AccessPolicy(
        scopes=["*"], condition=TemplatedText(content="base"), policy_data={ROLE_POINTER_KEY: role_name}
    )


@pytest.fixture
async def based(route_registry_restored: None, mem, pg, redis, monkeypatch) -> None:
    """The seeded roles, an administrator calling, and a committed generation serving the ``base`` tag alone."""
    _admin_caller(monkeypatch)
    commit_generation(route_registry, *_BASE_AREA)
    await seed_default_roles()


@pytest.mark.usefixtures("based")
async def test_a_tag_committed_after_the_seed_opens_at_once_and_closes_with_its_routes(redis):
    policy_version_before = redis.policy_version()
    assert await resolve_role_grants("editor", 1) == {"base": "write"}

    commit_generation(route_registry, *_BASE_AREA, *_NEW_AREA)
    assert await level_decision(_holder("editor"), None, "/api/added", "GET", 1) == (True, None)
    assert await level_decision(_holder("editor"), None, "/api/added", "POST", 1) == (True, None)
    assert await level_decision(_holder("viewer"), None, "/api/added", "GET", 1) == (True, None)
    assert await level_decision(_holder("viewer"), None, "/api/added", "POST", 1) == (
        False,
        DenialCause.LEVEL_MISS,
    )

    commit_generation(route_registry, *_BASE_AREA)
    assert await resolve_role_grants("editor", 1) == {"base": "write"}
    assert await resolve_role_grants("viewer", 1) == {"base": "read"}
    assert redis.policy_version() == policy_version_before


@pytest.mark.usefixtures("based")
async def test_the_readable_tags_of_a_role_without_a_map_follow_the_served_routes(pg: FakeAccessControlPg):
    from tai42_skeleton.access_control.feature_reach import principal_readable_feature_tags

    await apply_role("vic", "viewer")
    asked = {"base", "added"}
    assert await principal_readable_feature_tags("vic", asked) == {"base"}
    commit_generation(route_registry, *_BASE_AREA, *_NEW_AREA)
    assert await principal_readable_feature_tags("vic", asked) == asked
    commit_generation(route_registry, *_BASE_AREA)
    assert await principal_readable_feature_tags("vic", asked) == {"base"}


@pytest.mark.usefixtures("based")
async def test_a_saved_map_stays_as_saved_when_a_tag_is_added():
    await roles_ops.update_role("editor", {"base": "write"}, None)
    commit_generation(route_registry, *_BASE_AREA, *_NEW_AREA)
    assert await resolve_role_grants("editor", 2) == {"base": "write"}
    assert await level_decision(_holder("editor"), None, "/api/added", "GET", 2) == (
        False,
        DenialCause.LEVEL_MISS,
    )


@pytest.mark.usefixtures("based")
async def test_a_description_only_edit_keeps_the_role_following():
    edited = await roles_ops.update_role("editor", None, "reworded")
    assert edited["grants"] == {"base": "write"}
    assert edited["description"] == "reworded"
    commit_generation(route_registry, *_BASE_AREA, *_NEW_AREA)
    assert await resolve_role_grants("editor", 2) == {"base": "write", "added": "write"}


@pytest.mark.usefixtures("based")
async def test_a_single_tag_edit_starts_from_the_served_map_and_fixes_it():
    commit_generation(route_registry, *_BASE_AREA, *_NEW_AREA)
    edited = await roles_ops.modify_role_grants("viewer", upsert={"added": "write"})
    assert edited["grants"] == {"base": "read", "added": "write"}

    later = ProbeRoute("/api/later", tags=("later",))
    commit_generation(route_registry, *_BASE_AREA, *_NEW_AREA, later)
    assert await resolve_role_grants("viewer", 2) == {"base": "read", "added": "write"}


@pytest.mark.usefixtures("based")
async def test_a_role_covering_a_group_named_with_a_space_is_edited_listed_and_created(monkeypatch):
    commit_generation(route_registry, *_BASE_AREA, ProbeRoute("/api/grouped", tags=("My Plugin",)))
    edited = await roles_ops.modify_role_grants("editor", upsert={"base": "read"})
    assert edited["grants"] == {"base": "read", "My Plugin": "write"}
    assert await resolve_role_grants("editor", 2) == {"base": "read", "My Plugin": "write"}

    again = await roles_ops.modify_role_grants("editor", upsert={"My Plugin": "read"})
    assert again["grants"] == {"base": "read", "My Plugin": "read"}
    assert (await _listed_roles(monkeypatch))["editor"]["grants"] == {"base": "read", "My Plugin": "read"}

    created = await roles_ops.create_role("ops", "x", "editor", {"My Plugin": "read"})
    assert created["grants"] == {"My Plugin": "read"}


@pytest.mark.usefixtures("based")
async def test_a_single_tag_removal_reads_against_the_served_map():
    with pytest.raises(NotFoundError, match="added"):
        await roles_ops.modify_role_grants("editor", remove=["added"])
    commit_generation(route_registry, *_BASE_AREA, *_NEW_AREA)
    edited = await roles_ops.modify_role_grants("editor", remove=["added"])
    assert edited["grants"] == {"base": "write"}


@pytest.mark.usefixtures("based")
async def test_a_rollback_to_the_seeded_version_makes_the_role_follow_again():
    await roles_ops.update_role("editor", {}, None)
    rolled = await roles_ops.rollback_role("editor", 1)
    assert rolled["grants"] == {"base": "write"}
    commit_generation(route_registry, *_BASE_AREA, *_NEW_AREA)
    assert await resolve_role_grants("editor", 3) == {"base": "write", "added": "write"}


@pytest.mark.usefixtures("based")
async def test_every_role_body_answered_carries_a_map(monkeypatch):
    following = {"base": "write"}
    assert (await roles_ops.update_role("editor", None, "reworded"))["grants"] == following
    assert (await roles_ops.modify_role_grants("editor", upsert={"base": "read"}))["grants"] == {"base": "read"}
    assert (await roles_ops.rollback_role("editor", 1))["grants"] == following
    assert (await _listed_roles(monkeypatch))["editor"]["grants"] == following

    history = await roles_ops.list_role_versions("editor")
    assert [version["body"]["grants"] for version in history["versions"]] == [following, following, {"base": "read"}]
    events = [event["body"] for event in history["audit"]]
    assert [(event["before"]["grants"], event["after"]["grants"]) for event in events] == [
        (following, following),
        (following, {"base": "read"}),
        ({"base": "read"}, following),
    ]


@pytest.mark.usefixtures("based")
async def test_an_audit_event_keeps_the_map_the_role_served_when_it_was_recorded():
    async def trail() -> list[tuple[dict, dict]]:
        events = [event["body"] for event in (await roles_ops.list_role_versions("editor"))["audit"]]
        return [(event["before"]["grants"], event["after"]["grants"]) for event in events]

    await roles_ops.update_role("editor", {"base": "read"}, None)
    await roles_ops.rollback_role("editor", 1)
    recorded = [({"base": "write"}, {"base": "read"}), ({"base": "read"}, {"base": "write"})]

    commit_generation(route_registry, *_BASE_AREA, *_NEW_AREA)
    assert await trail() == recorded
    commit_generation(route_registry, *_NEW_AREA)
    assert await trail() == recorded


@pytest.mark.usefixtures("based")
async def test_the_audit_of_a_deleted_role_keeps_the_map_it_served():
    from tai42_skeleton.access_control.role_audit import role_audit

    await roles_ops.delete_role("viewer")
    commit_generation(route_registry, *_BASE_AREA, *_NEW_AREA)
    (deleted,) = await role_audit().list_events("viewer")
    assert deleted.body["before"]["grants"] == {"base": "read"}
    assert deleted.body["after"] is None


async def test_an_audit_event_without_a_body_on_one_side_keeps_it_absent(mem, pg, redis, monkeypatch):
    _admin_caller(monkeypatch)
    await seed_default_roles()
    await roles_ops.create_role("ops", "x", "editor", {})
    (created,) = (await roles_ops.list_role_versions("ops"))["audit"]
    assert created["body"]["before"] is None
    assert created["body"]["after"]["grants"] == {}


@pytest.mark.parametrize("base_tier", [None, "other"])
async def test_a_role_without_a_map_on_a_tier_that_gives_no_level_raises_at_the_gate(
    mem, pg, redis, base_tier: str | None
):
    await mem.create(
        "role",
        "mapless",
        {
            "name": "mapless",
            "description": "x",
            "scopes": ["*"],
            "base_tier": base_tier,
            "grants": None,
            "condition": {"content": "true"},
            "allow_all": False,
        },
    )
    with pytest.raises(ValueError, match="mapless"):
        await level_decision(_holder("mapless"), None, _a_grantable_read_route().path, "GET", 1)


def test_a_stored_role_holds_its_map_to_the_served_role_s_checks():
    with pytest.raises(ValueError, match="non-empty feature-group"):
        StoredRole(name="r", description="", grants={"": "read"})


async def test_new_tag_is_fail_closed_none(mem, pg, redis, monkeypatch):
    await seed_default_roles()
    # A brand-new tag is absent from every non-admin grant map → level none → the per-tag
    # check denies it (the grant_map_admits absent-tag rule).
    from tai42_skeleton.access_control.role_gate import grant_map_admits

    meta = _a_grantable_read_route()
    allowed, cause = grant_map_admits(meta, "GET", {"a-brand-new-tag": "write"})
    assert allowed is False
    assert cause is DenialCause.LEVEL_MISS


# -- audit trail -------------------------------------------------------------


async def test_audit_records_actor_and_before_after(mem, pg, redis, monkeypatch):
    _admin_caller(monkeypatch)
    await seed_default_roles()
    tag = _grantable_tag()
    await roles_ops.create_role("ops", "x", "editor", {tag: "read"})
    await roles_ops.update_role("ops", {tag: "write"}, None)

    history = await roles_ops.list_role_versions("ops")
    events = history["audit"]
    assert [e["body"]["action"] for e in events] == ["create", "edit"]
    assert all(e["body"]["actor"] == "root" for e in events)
    edit_event = events[1]["body"]
    assert edit_event["before"]["grants"] == {tag: "read"}
    assert edit_event["after"]["grants"] == {tag: "write"}


# -- distinguishable denials -------------------------------------------------


async def test_denial_causes_are_internally_distinguishable(mem, pg, redis, monkeypatch):
    await seed_default_roles()
    editor = AccessPolicy(
        scopes=["*"], condition=TemplatedText(content="editorbase"), policy_data={ROLE_POINTER_KEY: "editor"}
    )
    # A fenced route → HARD_FENCE.
    _, fence_cause = await level_decision(editor, None, "/api/marketplace/install", "POST", 1)
    assert fence_cause is DenialCause.HARD_FENCE
    # A grantable route on a tag the role does not hold → LEVEL_MISS.
    from tai42_skeleton.access_control.role_gate import grant_map_admits

    meta = _a_grantable_read_route()
    _, level_cause = grant_map_admits(meta, "GET", {})  # empty map → constant deny
    assert level_cause is DenialCause.LEVEL_MISS
    assert DenialCause.HARD_FENCE is not DenialCause.LEVEL_MISS is not DenialCause.SCOPE_MISS


# -- the admin control plane is HARD-FENCED to editor/viewer -----------------

_ADMIN_CONTROL_ROUTES = [
    ("/api/auth/roles", "GET"),
    ("/api/auth/roles", "POST"),
    ("/api/auth/roles/x", "PUT"),
    ("/api/auth/roles/x", "DELETE"),
    ("/api/auth/roles/x/versions", "GET"),
    ("/api/auth/roles/x/rollback", "POST"),
    ("/api/auth/api-keys/u/policy/versions", "GET"),
    ("/api/auth/api-keys/u/policy/rollback", "POST"),
]


async def test_admin_control_routes_hard_fenced_to_editor_and_viewer(mem, pg, redis):
    # The role/policy-administration routes are fenced/secret, so no per-tag level opens
    # them — every non-admin (editor + viewer) is a HARD_FENCE deny, whatever its grant map
    # holds. The action-class fence is the boundary.
    from tai42_skeleton.access_control.role_gate import grant_map_admits, resolve_route_meta

    await seed_default_roles()
    maps = {role: await _served_map(role) for role in ("editor", "viewer")}
    for path, method in _ADMIN_CONTROL_ROUTES:
        meta = resolve_route_meta(path, method)
        assert meta is not None, f"{method} {path} did not resolve"
        assert meta.action in ("fenced", "secret")
        for role in ("editor", "viewer"):
            allowed, cause = grant_map_admits(meta, method, maps[role])
            assert allowed is False
            assert cause is DenialCause.HARD_FENCE


async def test_served_maps_of_the_seeded_roles_hold_only_tags_a_level_opens(mem, pg, redis):
    # The access-control tag carries no route a level opens: its routes are admin-only or
    # self-service. A self-service route is admitted without a level, so the tag is in no
    # served map, and an editor still mints its own key.
    await seed_default_roles()
    assert "access-control" not in await _served_map("editor")
    assert "access-control" not in await _served_map("viewer")
    editor = AccessPolicy(
        scopes=["*"], condition=TemplatedText(content="editorbase"), policy_data={ROLE_POINTER_KEY: "editor"}
    )
    assert await level_decision(editor, None, "/api/auth/api-keys", "POST", 1) == (True, None)


async def test_editor_reaches_a_self_service_read_without_a_grant(mem, pg, redis):
    # A self-service read (GET /scopes) is admitted without a level: the editor's served map
    # holds no key for its tag, so the per-tag check alone would deny it, and the decision
    # admits it from the route's self-service declaration.
    from tai42_skeleton.access_control.role_gate import grant_map_admits, resolve_route_meta

    await seed_default_roles()
    meta = resolve_route_meta("/api/auth/scopes", "GET")  # list_scopes — a self-service read
    assert meta is not None
    assert meta.self_service is True
    editor = AccessPolicy(
        scopes=["*"], condition=TemplatedText(content="editorbase"), policy_data={ROLE_POINTER_KEY: "editor"}
    )
    assert await level_decision(editor, None, "/api/auth/scopes", "GET", 1) == (True, None)
    assert grant_map_admits(meta, "GET", await _served_map("editor")) == (False, DenialCause.LEVEL_MISS)


def _viewer_policy() -> AccessPolicy:
    return AccessPolicy(
        scopes=["*"], condition=TemplatedText(content="viewerbase"), policy_data={ROLE_POINTER_KEY: "viewer"}
    )


async def test_viewer_reaches_its_self_service_writes(mem, pg, redis):
    await seed_default_roles()
    viewer = _viewer_policy()
    assert await level_decision(viewer, None, "/api/auth/logout", "POST", 1) == (True, None)
    assert await level_decision(viewer, None, "/api/auth/api-keys", "POST", 1) == (True, None)


async def test_role_without_grants_reaches_its_self_service_writes(mem, pg, redis, monkeypatch):
    _admin_caller(monkeypatch)
    await seed_default_roles()
    await roles_ops.create_role("bare", "x", "viewer", {})
    bare = AccessPolicy(
        scopes=["*"], condition=TemplatedText(content="viewerbase"), policy_data={ROLE_POINTER_KEY: "bare"}
    )
    assert await level_decision(bare, None, "/api/auth/logout", "POST", 1) == (True, None)
    assert await level_decision(bare, None, "/api/auth/api-keys", "POST", 1) == (True, None)


async def test_self_service_fenced_routes_stay_admin_only(mem, pg, redis):
    await seed_default_roles()
    viewer = _viewer_policy()
    for path, method in (
        ("/api/auth/api-keys/u/policy/versions", "GET"),
        ("/api/auth/api-keys/u/policy/rollback", "POST"),
    ):
        meta = resolve_route_meta(path, method)
        assert meta is not None, f"{method} {path} did not resolve"
        assert meta.self_service is True
        assert await level_decision(viewer, None, path, method, 1) == (False, DenialCause.HARD_FENCE)


async def test_non_self_service_write_still_needs_the_level(mem, pg, redis):
    await seed_default_roles()
    meta = resolve_route_meta("/api/auth/scopes", "POST")
    assert meta is not None
    assert meta.action == "write"
    assert meta.self_service is False
    assert await level_decision(_viewer_policy(), None, "/api/auth/scopes", "POST", 1) == (
        False,
        DenialCause.LEVEL_MISS,
    )


def test_grantable_tags_exclude_self_service_and_control_plane_routes() -> None:
    from tai42_skeleton.access_control.role_gate import role_reach

    def reach(path: str, method: str) -> str:
        meta = resolve_route_meta(path, method)
        assert meta is not None, f"{method} {path} did not resolve"
        return role_reach(meta)

    assert "access-control" not in grantable_feature_tags()
    assert reach("/api/auth/api-keys", "POST") == "self_service"
    assert reach("/api/auth/scopes", "POST") == "admin_only"
    assert reach("/api/auth/api-keys/u/policy/versions", "GET") == "admin_only"
    assert reach("/api/tools", "GET") == "level"
    assert reach("/health", "GET") == "public"


@pytest.mark.parametrize(
    ("path", "reach"),
    [
        ("/api/auth", "admin_only"),
        ("/api/auth/x", "admin_only"),
        ("/api/auth0/x", "level"),
        ("/api/authors", "level"),
    ],
)
@pytest.mark.usefixtures("route_registry_restored")
def test_only_the_control_plane_prefix_is_fenced_not_an_address_that_begins_alike(path: str, reach: str) -> None:
    from tai42_skeleton.access_control.role_gate import role_reach
    from tai42_skeleton.app.route_registry.registry import route_registry

    record_route(route_registry, ProbeRoute(path, tags=("probe",)))
    (meta,) = [meta for meta in route_registry.pending_routes() if meta.path == path and meta.tags == ("probe",)]
    assert role_reach(meta) == reach


async def test_grant_on_a_tag_no_level_opens_is_refused(mem, pg, redis, monkeypatch):
    _admin_caller(monkeypatch)
    await seed_default_roles()
    for tag, level in (("access-control", "write"), ("health", "read")):
        with pytest.raises(BadRequestError) as excinfo:
            await roles_ops.create_role("acx", "x", "viewer", {tag: level})
        assert "admin-only, self-service or public" in str(excinfo.value)
        assert tag in str(excinfo.value)


def test_scope_and_public_route_mutations_keep_the_write_class() -> None:
    # The scope + public-route mutations keep the ``write`` action class: no action-class
    # fence. A seeded editor/viewer is denied them by the base-tier /api/auth jq ceiling
    # (pinned in the editor/viewer jq matrices), not the fence. Pin the write class +
    # authed=True here so a re-fence regression is caught.
    from tai42_skeleton.app.route_registry.scan import load_all_routes

    write_mutations = {
        ("/api/auth/scopes", "POST"),
        ("/api/auth/scopes/urls", "DELETE"),
        ("/api/auth/scopes/{scope_id}", "DELETE"),
        ("/api/auth/public-routes", "POST"),
        ("/api/auth/public-routes", "DELETE"),
    }
    by_key = {(meta.path, method): meta for meta in load_all_routes() for method in meta.methods}
    for key in write_mutations:
        meta = by_key.get(key)
        assert meta is not None, f"{key} not registered"
        assert meta.action == "write", f"{key} is {meta.action!r}, expected write"
        assert meta.authed is True, f"{key} must be authed=True"


# -- description-only edit keeps the grant map -------------------------------


async def test_description_only_edit_keeps_grants(mem, pg, redis, monkeypatch):
    _admin_caller(monkeypatch)
    await seed_default_roles()
    tag = _grantable_tag()
    await roles_ops.create_role("ops", "x", "editor", {tag: "write"})
    edited = await roles_ops.update_role("ops", None, "new desc")  # grants=None → keep
    assert edited["grants"] == {tag: "write"}  # the grant map survived
    assert edited["description"] == "new desc"


async def test_edit_with_grants_replaces_them(mem, pg, redis, monkeypatch):
    _admin_caller(monkeypatch)
    await seed_default_roles()
    tag = _grantable_tag()
    await roles_ops.create_role("ops", "x", "editor", {tag: "write"})
    edited = await roles_ops.update_role("ops", {tag: "read"}, None)
    assert edited["grants"] == {tag: "read"}


async def test_update_role_validates_before_persist(mem, pg, redis, monkeypatch):
    _admin_caller(monkeypatch)
    await seed_default_roles()
    await roles_ops.create_role("ops", "x", "editor", {})
    with pytest.raises(BadRequestError):
        await roles_ops.update_role("ops", {"does-not-exist": "read"}, None)
    # The rejected edit never persisted a version.
    history = await roles_ops.list_role_versions("ops")
    assert len(history["versions"]) == 1  # only the create


# -- level_satisfies / grant_map_admits read<->write matrix ------------------


def test_level_satisfies_matrix():
    from tai42_skeleton.access_control.role_gate import level_satisfies

    assert level_satisfies("write", "read") is True
    assert level_satisfies("write", "write") is True
    assert level_satisfies("read", "read") is True
    assert level_satisfies("read", "write") is False
    assert level_satisfies("none", "read") is False
    assert level_satisfies("none", "write") is False


def test_grant_map_admits_read_write_matrix():
    from tai42_skeleton.access_control.role_gate import grant_map_admits

    read_meta = _a_grantable_read_route()
    write_meta = _a_grantable_write_route()
    rtag = read_meta.tags[0]
    wtag = write_meta.tags[0]
    rmethod = next(m for m in read_meta.methods if m in ("GET", "HEAD", "OPTIONS"))
    wmethod = next(m for m in write_meta.methods if m in ("POST", "PUT", "PATCH", "DELETE"))
    # a read-level grant admits a read route but is DENIED on a write route
    assert grant_map_admits(read_meta, rmethod, {rtag: "read"}) == (True, None)
    assert grant_map_admits(write_meta, wmethod, {wtag: "read"}) == (False, DenialCause.LEVEL_MISS)
    # a write-level grant admits BOTH a read and a write route
    assert grant_map_admits(read_meta, rmethod, {rtag: "write"}) == (True, None)
    assert grant_map_admits(write_meta, wmethod, {wtag: "write"}) == (True, None)
    # none / absent denies all
    assert grant_map_admits(read_meta, rmethod, {rtag: "none"}) == (False, DenialCause.LEVEL_MISS)
    assert grant_map_admits(read_meta, rmethod, {}) == (False, DenialCause.LEVEL_MISS)


# -- templated route resolution (single-segment + greedy :path) --------------


def test_resolve_templated_routes():
    from tai42_skeleton.access_control.role_gate import resolve_route_meta

    single = resolve_route_meta("/api/auth/roles/myrole/versions", "GET")
    assert single is not None
    assert single.path == "/api/auth/roles/{name}/versions"
    assert single.action == "secret"

    greedy = resolve_route_meta("/api/storage/resources/a/b/c/content", "GET")
    assert greedy is not None
    assert greedy.path == "/api/storage/resources/{resource_id:path}/content"


# -- delete + rollback audit before->after -----------------------------------


async def test_rollback_and_delete_audit_before_after(mem, pg, redis, monkeypatch):
    _admin_caller(monkeypatch)
    await seed_default_roles()
    tag = _grantable_tag()
    await roles_ops.create_role("ops", "x", "editor", {tag: "read"})  # v1
    await roles_ops.update_role("ops", {tag: "write"}, None)  # v2
    await roles_ops.rollback_role("ops", 1)  # roll back to v1

    history = await roles_ops.list_role_versions("ops")
    events = [e["body"] for e in history["audit"]]
    assert [e["action"] for e in events] == ["create", "edit", "rollback"]
    rb = events[2]
    assert rb["actor"] == "root"
    assert rb["before"]["grants"] == {tag: "write"}  # the active body BEFORE the rollback
    assert rb["after"]["grants"] == {tag: "read"}  # the version rolled back to

    await roles_ops.delete_role("ops")
    # The role is gone, but its audit trail survives the hard delete (a separate kind), so
    # read it through the audit view directly.
    from tai42_skeleton.access_control.role_audit import role_audit

    delete_event = (await role_audit().list_events("ops"))[-1].body
    assert delete_event["action"] == "delete"
    assert delete_event["actor"] == "root"
    assert delete_event["before"]["grants"] == {tag: "read"}  # the body before delete
    assert delete_event["after"] is None


# -- the list-roles op is admin-only (op-level backstop) ---------------------


async def test_list_roles_op_requires_admin(mem, pg, redis, monkeypatch):
    from tai42_skeleton.operations._authority import Caller
    from tai42_skeleton.operations.api_keys import capabilities

    caller = Caller(caller_id="ed", policy=AccessPolicy(scopes=["*"]), is_admin=False, owner_claim=None)

    async def _resolve():
        return caller

    monkeypatch.setattr(capabilities, "resolve_caller", _resolve)
    with pytest.raises(ForbiddenError):
        await capabilities.list_roles()


# -- atomic role mutation + audit (the unit of work) -------------------------


async def test_role_change_and_audit_commit_together(mem, pg, redis, monkeypatch):
    _admin_caller(monkeypatch)
    await seed_default_roles()
    await roles_ops.create_role("ops", "x", "editor", {})
    # Both the role and its audit event landed.
    assert ("role", "ops") in mem.docs
    history = await roles_ops.list_role_versions("ops")
    assert [e["body"]["action"] for e in history["audit"]] == ["create"]


async def test_audit_failure_rolls_back_the_role_mutation(mem, pg, redis, monkeypatch):
    _admin_caller(monkeypatch)
    await seed_default_roles()
    from tai42_skeleton.access_control import role_audit as role_audit_module

    async def _boom(self, *args, **kwargs):
        raise RuntimeError("audit down")

    monkeypatch.setattr(role_audit_module.RoleAuditView, "record", _boom)
    with pytest.raises(RuntimeError, match="audit down"):
        await roles_ops.create_role("ops", "x", "editor", {})
    # The audit append failed INSIDE the transaction, so the role write rolled back too:
    # no live role, no audit row — never a privilege change without its audit record.
    assert ("role", "ops") not in mem.docs
    assert ("role_audit", "ops") not in mem.docs


async def test_version_bump_only_after_commit(mem, pg, redis, monkeypatch):
    _admin_caller(monkeypatch)
    await seed_default_roles()
    before = redis.policy_version()
    await roles_ops.create_role("ops", "x", "editor", {})
    after = redis.policy_version()
    assert after == before + 1  # a successful commit bumps once

    # A mutation whose audit append fails rolls back and does NOT bump (the bump is
    # strictly after the commit, never before it).
    from tai42_skeleton.access_control import role_audit as role_audit_module

    async def _boom(self, *args, **kwargs):
        raise RuntimeError("audit down")

    monkeypatch.setattr(role_audit_module.RoleAuditView, "record", _boom)
    with pytest.raises(RuntimeError, match="audit down"):
        await roles_ops.create_role("ops2", "x", "editor", {})
    assert redis.policy_version() == after  # no bump on rollback


# -- the read-modify-write's locking read rides the transaction --------------


async def test_update_role_before_read_is_locked_inside_the_tx(mem, pg, redis, monkeypatch):
    _admin_caller(monkeypatch)
    await seed_default_roles()
    tag = _grantable_tag()
    await roles_ops.create_role("ops", "x", "editor", {tag: "read"})

    calls: list[tuple[str, str, object, bool]] = []
    orig = mem.get_active_body

    async def _spy(kind, name, *, tx=None, for_update=False):
        calls.append((kind, name, tx, for_update))
        return await orig(kind, name, tx=tx, for_update=for_update)

    monkeypatch.setattr(mem, "get_active_body", _spy)

    edited = await roles_ops.update_role("ops", {tag: "write"}, None)
    assert edited["grants"] == {tag: "write"}

    # The role before-read rode the transaction (tx not None) AND took the row lock
    # (for_update=True): the read-modify-write's locking read happens INSIDE the tx, on the
    # tx connection, before the new body is computed — never an unlocked out-of-tx read.
    role_reads = [(tx, for_update) for kind, name, tx, for_update in calls if kind == "role" and name == "ops"]
    assert role_reads, "update_role never read the active role body"
    assert all(tx is not None for tx, _ in role_reads)
    assert any(for_update for _, for_update in role_reads)
    # Every get_active_body during the mutation rode the tx — none opened a second pooled
    # connection while the transaction held one (the pool-exhaustion guard).
    assert all(tx is not None for _kind, _name, tx, _fu in calls)


async def test_second_edit_reads_first_edits_committed_body_no_lost_update(mem, pg, redis, monkeypatch):
    _admin_caller(monkeypatch)
    await seed_default_roles()
    tag = _grantable_tag()
    await roles_ops.create_role("ops", "x", "editor", {tag: "read"})  # v1
    await roles_ops.update_role("ops", {tag: "write"}, None)  # v2: before = v1 grants (read)
    await roles_ops.update_role("ops", None, "desc2")  # v3: description-only, keeps grants

    history = await roles_ops.list_role_versions("ops")
    audit = [e["body"] for e in history["audit"]]
    assert [e["action"] for e in audit] == ["create", "edit", "edit"]
    # The third edit's ``before`` is the SECOND edit's committed body (grants=write), proving
    # the before-read is the live current body captured inside the tx — not a stale snapshot
    # that would silently drop the second edit's grant change (a lost update).
    assert audit[2]["before"]["grants"] == {tag: "write"}
    assert audit[2]["after"]["grants"] == {tag: "write"}  # description-only edit kept the grants


# -- modify_role_grants: set/remove single tag grants ------------------------


def _two_grantable_tags() -> tuple[str, str]:
    tags = sorted(grantable_feature_tags())
    assert len(tags) >= 2, "need at least two grantable tags for the set/remove tests"
    return tags[0], tags[1]


async def test_modify_grants_set_upserts_new_and_overwrites_existing(mem, pg, redis, monkeypatch):
    _admin_caller(monkeypatch)
    await seed_default_roles()
    a, b = _two_grantable_tags()
    await roles_ops.create_role("ops", "x", "editor", {a: "read"})
    edited = await roles_ops.modify_role_grants("ops", upsert={a: "write", b: "read"})
    assert edited["grants"][a] == "write"  # existing tag overwritten (the sanctioned upsert)
    assert edited["grants"][b] == "read"  # new tag added


async def test_modify_grants_remove_drops_tag(mem, pg, redis, monkeypatch):
    _admin_caller(monkeypatch)
    await seed_default_roles()
    a, b = _two_grantable_tags()
    await roles_ops.create_role("ops", "x", "editor", {a: "read", b: "write"})
    edited = await roles_ops.modify_role_grants("ops", remove=[a])
    assert a not in edited["grants"]
    assert edited["grants"][b] == "write"


async def test_modify_grants_set_and_remove_in_one_call(mem, pg, redis, monkeypatch):
    _admin_caller(monkeypatch)
    await seed_default_roles()
    a, b = _two_grantable_tags()
    await roles_ops.create_role("ops", "x", "editor", {a: "read"})
    edited = await roles_ops.modify_role_grants("ops", upsert={b: "write"}, remove=[a])
    assert a not in edited["grants"]
    assert edited["grants"][b] == "write"


async def test_modify_grants_both_empty_400(mem, pg, redis, monkeypatch):
    _admin_caller(monkeypatch)
    await seed_default_roles()
    await roles_ops.create_role("ops", "x", "editor", {})
    with pytest.raises(BadRequestError, match="nothing to change"):
        await roles_ops.modify_role_grants("ops")


async def test_modify_grants_overlapping_tag_400(mem, pg, redis, monkeypatch):
    _admin_caller(monkeypatch)
    await seed_default_roles()
    a, _ = _two_grantable_tags()
    await roles_ops.create_role("ops", "x", "editor", {a: "read"})
    with pytest.raises(BadRequestError, match="both upsert and remove"):
        await roles_ops.modify_role_grants("ops", upsert={a: "write"}, remove=[a])


async def test_modify_grants_absent_remove_404_names_tags(mem, pg, redis, monkeypatch):
    _admin_caller(monkeypatch)
    await seed_default_roles()
    a, b = _two_grantable_tags()
    await roles_ops.create_role("ops", "x", "editor", {a: "read"})  # b is not on the map
    with pytest.raises(NotFoundError, match=b):
        await roles_ops.modify_role_grants("ops", remove=[b])


async def test_modify_grants_unknown_role_404(mem, pg, redis, monkeypatch):
    _admin_caller(monkeypatch)
    await seed_default_roles()
    a, _ = _two_grantable_tags()
    with pytest.raises(NotFoundError, match="unknown role"):
        await roles_ops.modify_role_grants("nope", upsert={a: "read"})


async def test_modify_grants_reserved_admin_forbidden(mem, pg, redis, monkeypatch):
    _admin_caller(monkeypatch)
    await seed_default_roles()
    a, _ = _two_grantable_tags()
    with pytest.raises(ForbiddenError):
        await roles_ops.modify_role_grants("admin", upsert={a: "read"})


async def test_modify_grants_allow_all_forbidden(mem, pg, redis, monkeypatch):
    _admin_caller(monkeypatch)
    await seed_default_roles()
    a, _ = _two_grantable_tags()
    await mem.create(
        "role",
        "super",
        {"name": "super", "description": "x", "scopes": ["*"], "grants": {}, "condition": None, "allow_all": True},
    )
    with pytest.raises(ForbiddenError, match="allow_all"):
        await roles_ops.modify_role_grants("super", upsert={a: "read"})


async def test_modify_grants_invalid_level_400_via_validate_grants(mem, pg, redis, monkeypatch):
    _admin_caller(monkeypatch)
    await seed_default_roles()
    a, _ = _two_grantable_tags()
    await roles_ops.create_role("ops", "x", "editor", {})
    with pytest.raises(BadRequestError, match="grant level"):
        await roles_ops.modify_role_grants("ops", upsert={a: "bogus"})
    # The rejected edit never persisted a version beyond the create.
    history = await roles_ops.list_role_versions("ops")
    assert len(history["versions"]) == 1


async def test_update_role_rejects_invalid_level_via_direct_op_call(mem, pg, redis, monkeypatch):
    # The sanctioned ``_validate_grants`` extension closes update_role's projection-path gap:
    # model validation is skipped on the direct op-call path (and on any extractor route), so a
    # bad LEVEL must be refused loudly in the op layer, not only by the request model.
    _admin_caller(monkeypatch)
    await seed_default_roles()
    a, _ = _two_grantable_tags()
    await roles_ops.create_role("ops", "x", "editor", {})
    with pytest.raises(BadRequestError, match="grant level"):
        await roles_ops.update_role("ops", {a: "bogus"}, None)
    history = await roles_ops.list_role_versions("ops")
    assert len(history["versions"]) == 1  # only the create persisted


async def test_modify_grants_records_edit_audit(mem, pg, redis, monkeypatch):
    _admin_caller(monkeypatch)
    await seed_default_roles()
    a, b = _two_grantable_tags()
    await roles_ops.create_role("ops", "x", "editor", {a: "read"})
    await roles_ops.modify_role_grants("ops", upsert={b: "write"}, remove=[a])

    history = await roles_ops.list_role_versions("ops")
    events = [e["body"] for e in history["audit"]]
    assert [e["action"] for e in events] == ["create", "edit"]
    edit = events[1]
    assert edit["actor"] == "root"
    assert edit["before"]["grants"] == {a: "read"}
    assert edit["after"]["grants"] == {b: "write"}


# -- role_write_transaction: one bump after commit ----------------------------


async def test_role_write_transaction_bumps_once_after_commit(mem, pg, redis):
    from tai42_skeleton.access_control.role_apply import role_write_transaction

    before = redis.policy_version()
    async with role_write_transaction() as tx:
        # Inside the body nothing is invalidated yet: the write is not committed.
        assert tx is not None
        assert redis.policy_version() == before
    assert redis.policy_version() == before + 1


async def test_role_write_transaction_does_not_bump_on_rollback(mem, pg, redis):
    from tai42_skeleton.access_control.role_apply import role_write_transaction

    before = redis.policy_version()
    with pytest.raises(RuntimeError, match="body failed"):
        async with role_write_transaction():
            raise RuntimeError("body failed")
    assert redis.policy_version() == before


async def test_every_role_definition_writer_bumps_exactly_once(mem, pg, redis, monkeypatch):
    _admin_caller(monkeypatch)
    await seed_default_roles()
    tag = _grantable_tag()

    v = redis.policy_version()
    await roles_ops.create_role("ops", "x", "editor", {})
    assert redis.policy_version() == v + 1
    await roles_ops.update_role("ops", None, "y")
    assert redis.policy_version() == v + 2
    await roles_ops.modify_role_grants("ops", upsert={tag: "read"})
    assert redis.policy_version() == v + 3
    await roles_ops.rollback_role("ops", 1)
    assert redis.policy_version() == v + 4
    await roles_ops.delete_role("ops")
    assert redis.policy_version() == v + 5


async def test_role_write_transaction_closes_its_stack_after_the_commit_s_bump(mem, pg, redis):
    from tai42_skeleton.access_control.role_apply import role_write_transaction

    before = redis.policy_version()
    at_release: list[int] = []

    async def release() -> None:
        at_release.append(redis.policy_version())

    async with AsyncExitStack() as hold, role_write_transaction(hold):
        hold.push_async_callback(release)
    assert at_release == [before + 1]


async def test_a_release_that_raises_after_the_commit_raises_after_the_bump(mem, pg, redis):
    from tai42_skeleton.access_control.role_apply import role_write_transaction

    before = redis.policy_version()

    async def release_fails() -> None:
        raise ConnectionError("the records connection was lost at its commit")

    with pytest.raises(ConnectionError, match="lost at its commit"):
        async with AsyncExitStack() as hold, role_write_transaction(hold):
            hold.push_async_callback(release_fails)
    assert redis.policy_version() == before + 1


async def test_a_release_that_raises_after_the_body_raised_raises_chained_to_it_and_bumps_nothing(mem, pg, redis):
    from tai42_skeleton.access_control.role_apply import role_write_transaction

    before = redis.policy_version()

    async def release_fails() -> None:
        raise ConnectionError("the records connection was lost")

    hold = AsyncExitStack()
    hold.push_async_callback(release_fails)
    with pytest.raises(ConnectionError, match="was lost") as caught:
        async with hold, role_write_transaction(hold):
            raise RuntimeError("body failed")
    assert isinstance(caught.value.__context__, RuntimeError)
    assert redis.policy_version() == before


async def test_a_bump_that_raises_after_the_commit_raises_and_closes_the_stack(mem, pg, redis, monkeypatch):
    from tai42_skeleton.access_control.role_apply import role_write_transaction

    released: list[bool] = []

    async def bump_fails() -> int | None:
        raise ConnectionError("the policy version could not be bumped")

    async def release() -> None:
        released.append(True)

    monkeypatch.setattr(policy_version, "bump_policy_version", bump_fails)
    hold = AsyncExitStack()
    hold.push_async_callback(release)
    with pytest.raises(ConnectionError, match="could not be bumped"):
        async with role_write_transaction(hold):
            pass
    assert released == [True]
