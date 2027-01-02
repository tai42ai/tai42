"""Owner-aware ownership rules on the api-keys router.

Drives the route handlers directly with the caller contextvar bound and the
management backends faked, covering the admin discriminator, the non-admin
create/edit/revoke/list matrix, the laundered-key pin, and the capabilities/roles
routes.
"""

from __future__ import annotations

import pytest
from starlette.requests import Request
from tai42_contract.access_control import OWNER_USER_ID_CLAIM
from tai42_kit.access_control import registry
from tai42_kit.settings import reset_all_settings

import tai42_skeleton.routers.api_keys as router
from tai42_skeleton.access_control import api_key_lifecycle
from tai42_skeleton.access_control.policy_store import ac_policy_store
from tai42_skeleton.operations._authority import resolve_caller
from tai42_skeleton.versioning import store as versioning_module

from .._fakes.access_control_gate import set_access_control
from .._fakes.caller_identity import bound_caller_identity
from .._fakes.memory_versioned_store import MemoryVersionedStore
from .._fakes.no_identity_provider import NoIdentityProvider
from .._http_requests import json_request
from .._http_responses import response_data
from .._identity_provider import install_sole_identity_provider
from ..access_control.conftest import (
    FakeAccessControlPg,
    FakeRedis,
    SpyApiKeyProvider,
    install_access_control_stores,
)


@pytest.fixture
def wired(monkeypatch, process_app_bound):
    """The key routes over faked stores and a spy identity provider, access control on."""
    set_access_control(monkeypatch, enable=True)
    pg = FakeAccessControlPg()
    redis = FakeRedis(strings={})
    install_access_control_stores(monkeypatch, pg, redis)
    # ``_record_policy_version`` writes history through the versioned store — fake it.
    monkeypatch.setattr(versioning_module, "versioned_store", lambda: MemoryVersionedStore())
    spy = SpyApiKeyProvider()
    install_sole_identity_provider(spy)
    return pg, spy


def _req(payload: dict | None = None, *, path_params: dict | None = None, method: str = "POST") -> Request:
    return json_request(method, "/api/auth/api-keys", body=payload or {}, **(path_params or {}))


async def _call(handler, caller_id: str, req: Request):
    with bound_caller_identity(caller_id):
        return await handler(req)


def _seed_caller(pg: FakeAccessControlPg, caller_id: str, *, scopes, condition=None, owner=None):
    policy_data = {OWNER_USER_ID_CLAIM: owner} if owner is not None else {}
    cond = {"content": condition} if isinstance(condition, str) else condition
    pg.add_policy(caller_id, scopes=scopes, condition=cond, policy_data=policy_data)
    if owner is None:
        # A top-level caller (not an owned key) is a principal that can own the keys it mints.
        pg.add_principal(caller_id)


# -- admin discriminator -----------------------------------------------------


async def test_admin_creates_self_owned_key_by_default(wired):
    pg, spy = wired
    _seed_caller(pg, "admin1", scopes=["*"])
    resp = await _call(router.create_api_key, "admin1", _req({"user_id": "k1", "description": "d", "scopes": ["*"]}))
    assert resp.status_code == 200
    # The ownerless option is gone: an admin's mint defaults to its own principal.
    assert spy.provision_owners["k1"] == "admin1"


async def test_admin_may_mint_for_a_named_service_principal(wired):
    pg, spy = wired
    _seed_caller(pg, "admin1", scopes=["*"])
    pg.add_principal("svc", kind="service", display_name="A Service")
    resp = await _call(
        router.create_api_key,
        "admin1",
        _req({"user_id": "k1", "description": "d", "scopes": ["*"], "owner_user_id": "svc"}),
    )
    assert resp.status_code == 200
    assert spy.provision_owners["k1"] == "svc"


async def test_star_scope_with_condition_is_not_admin(wired):
    # A role-holder: ["*"] scopes PLUS a condition classifies NON-admin, so its explicit
    # other-owner create is forced/rejected.
    pg, _spy = wired
    _seed_caller(pg, "editor1", scopes=["*"], condition='.request.path == "/x"')
    resp = await _call(
        router.create_api_key,
        "editor1",
        _req({"user_id": "k1", "description": "d", "scopes": [], "owner_user_id": "someone-else"}),
    )
    assert resp.status_code == 403


async def test_laundered_owned_star_key_is_not_admin(wired):
    # A condition-free ["*"] key that is itself OWNED must still classify NON-admin (the
    # owner-claim conjunct), so it cannot revoke another user's key.
    pg, _spy = wired
    _seed_caller(pg, "laundered", scopes=["*"], owner="human")
    pg.add_policy("victim-key", scopes=["a"], policy_data={OWNER_USER_ID_CLAIM: "other"})
    resp = await _call(router.revoke_api_key, "laundered", _req(path_params={"user_id": "victim-key"}, method="DELETE"))
    assert resp.status_code == 403


# -- non-admin create --------------------------------------------------------


async def test_non_admin_create_forces_self_owner(wired):
    pg, spy = wired
    _seed_caller(pg, "alice", scopes=["read"])
    # No scope (a condition alone) keeps the mint's route-validation out of scope; the pin is
    # the forced self-ownership, not scope validity.
    resp = await _call(
        router.create_api_key,
        "alice",
        _req({"user_id": "k1", "description": "d", "scopes": [], "condition": {"content": "true"}}),
    )
    assert resp.status_code == 200
    assert spy.provision_owners["k1"] == "alice"


async def test_non_admin_create_rejects_other_owner(wired):
    pg, _spy = wired
    _seed_caller(pg, "alice", scopes=["read"])
    resp = await _call(
        router.create_api_key,
        "alice",
        _req({"user_id": "k1", "description": "d", "scopes": ["read"], "owner_user_id": "bob"}),
    )
    assert resp.status_code == 403


async def test_non_admin_create_rejects_superset_scopes(wired):
    pg, _spy = wired
    _seed_caller(pg, "alice", scopes=["read"])
    resp = await _call(
        router.create_api_key, "alice", _req({"user_id": "k1", "description": "d", "scopes": ["read", "write"]})
    )
    assert resp.status_code == 400


async def test_owned_key_cannot_mint(wired):
    pg, _spy = wired
    _seed_caller(pg, "ownedcaller", scopes=["read"], owner="human")
    resp = await _call(
        router.create_api_key, "ownedcaller", _req({"user_id": "k1", "description": "d", "scopes": ["*"]})
    )
    assert resp.status_code == 403


# -- non-admin edit / revoke -------------------------------------------------


async def test_non_admin_revoke_own_key(wired):
    pg, _spy = wired
    _seed_caller(pg, "alice", scopes=["read"])
    # A key alice owns.
    await api_key_lifecycle.add_user_api_key("k1", "d", ["*"], owner_user_id="alice")
    resp = await _call(router.revoke_api_key, "alice", _req(path_params={"user_id": "k1"}, method="DELETE"))
    assert resp.status_code == 200


@pytest.mark.parametrize("step", ["counters", "identity", "row"])
async def test_an_owner_repeats_a_revoke_that_was_left_half_finished(wired, monkeypatch, step):
    pg, spy = wired
    _seed_caller(pg, "alice", scopes=["read"])
    await api_key_lifecycle.add_user_api_key("k1", "d", ["*"], owner_user_id="alice")

    async def _down(*_args, **_kwargs):
        raise RuntimeError("store down")

    def _revoke():
        return _call(router.revoke_api_key, "alice", _req(path_params={"user_id": "k1"}, method="DELETE"))

    with monkeypatch.context() as fault:
        if step == "counters":
            fault.setattr(FakeRedis, "delete", _down)
        elif step == "identity":
            fault.setattr(spy, "revoke", _down)
        else:
            fault.setattr(pg, "fault", ("DELETE FROM access_control_policies", RuntimeError("store down")))
        with pytest.raises(RuntimeError, match="store down"):
            await _revoke()
    resp = await _revoke()
    assert resp.status_code == 200
    assert pg.policy("k1") is None
    assert spy.identities == {}


async def test_non_admin_revoke_others_key_forbidden(wired):
    pg, _spy = wired
    _seed_caller(pg, "alice", scopes=["read"])
    pg.add_policy("k1", scopes=["a"], policy_data={OWNER_USER_ID_CLAIM: "bob"})
    resp = await _call(router.revoke_api_key, "alice", _req(path_params={"user_id": "k1"}, method="DELETE"))
    assert resp.status_code == 403


async def test_a_non_admin_key_edits_its_own_row_as_its_principal(wired):
    pg, _spy = wired
    _seed_caller(pg, "alice", scopes=["read"])
    await api_key_lifecycle.add_user_api_key("alice-key", "d", ["*"], owner_user_id="alice")
    resp = await _call(
        router.edit_api_key,
        "alice-key",
        _req({"description": "d2"}, path_params={"user_id": "alice-key"}, method="PUT"),
    )
    assert resp.status_code == 200


async def test_a_non_admin_key_revokes_another_key_of_its_principal(wired):
    pg, _spy = wired
    _seed_caller(pg, "alice", scopes=["read"])
    await api_key_lifecycle.add_user_api_key("alice-key", "d", ["*"], owner_user_id="alice")
    await api_key_lifecycle.add_user_api_key("alice-other", "d", ["*"], owner_user_id="alice")
    resp = await _call(
        router.revoke_api_key, "alice-key", _req(path_params={"user_id": "alice-other"}, method="DELETE")
    )
    assert resp.status_code == 200


async def test_a_non_admin_key_edits_no_key_of_another_principal(wired):
    pg, _spy = wired
    _seed_caller(pg, "alice", scopes=["read"])
    await api_key_lifecycle.add_user_api_key("alice-key", "d", ["*"], owner_user_id="alice")
    pg.add_policy("k1", scopes=["read"], policy_data={OWNER_USER_ID_CLAIM: "bob"})
    resp = await _call(
        router.edit_api_key, "alice-key", _req({"description": "d2"}, path_params={"user_id": "k1"}, method="PUT")
    )
    assert resp.status_code == 403


async def _is_admin(caller_id: str) -> bool:
    with bound_caller_identity(caller_id):
        return (await resolve_caller()).is_admin


async def test_a_conditioned_key_of_an_admin_cannot_clear_its_own_condition(wired):
    pg, _spy = wired
    _seed_caller(pg, "boss", scopes=["*"])
    _seed_caller(pg, "boss-key", scopes=["*"], condition='.request.path != "/nowhere"', owner="boss")
    assert await _is_admin("boss-key") is False
    resp = await _call(
        router.edit_api_key, "boss-key", _req({"condition": None}, path_params={"user_id": "boss-key"}, method="PUT")
    )
    assert resp.status_code == 403
    assert await _is_admin("boss-key") is False


@pytest.mark.parametrize(
    "updates",
    [
        pytest.param({"condition": None}, id="condition"),
        pytest.param({"scopes": ["*"]}, id="scopes"),
        pytest.param({"policy_data": {"disabled": False}}, id="policy_data"),
    ],
)
async def test_a_key_changes_no_grant_of_a_sibling_key(wired, updates):
    pg, _spy = wired
    _seed_caller(pg, "alice", scopes=["*"], condition='.request.path != "/a"')
    _seed_caller(pg, "alice-narrow", scopes=["*"], condition='.request.path == "/only"', owner="alice")
    _seed_caller(pg, "alice-other", scopes=["*"], condition='.request.path == "/only"', owner="alice")
    resp = await _call(
        router.edit_api_key, "alice-narrow", _req(updates, path_params={"user_id": "alice-other"}, method="PUT")
    )
    assert resp.status_code == 403
    assert pg.policy("alice-other")["condition"] == {"content": '.request.path == "/only"'}


def _seed_scope_routes(pg: FakeAccessControlPg) -> None:
    for scope_id in ("scope-a", "scope-b", "scope-c"):
        pg.add_route(f"/{scope_id}", scope_id)


@pytest.mark.parametrize(
    "body", [pytest.param({"add": ["scope-b"]}, id="add"), pytest.param({"remove": ["scope-c"]}, id="remove")]
)
async def test_a_key_changes_no_scope_of_a_key_of_its_principal(wired, body):
    pg, _spy = wired
    _seed_scope_routes(pg)
    _seed_caller(pg, "alice", scopes=["scope-a", "scope-b"])
    _seed_caller(pg, "alice-key", scopes=["scope-a", "scope-b"], owner="alice")
    _seed_caller(pg, "alice-other", scopes=["scope-a", "scope-c"], owner="alice")
    resp = await _call(router.modify_api_key_scopes, "alice-key", _req(body, path_params={"user_id": "alice-other"}))
    assert resp.status_code == 403
    assert pg.policy("alice-other")["scopes"] == ["scope-a", "scope-c"]


async def test_a_non_admin_account_changes_the_scopes_of_its_own_key(wired):
    pg, _spy = wired
    _seed_scope_routes(pg)
    _seed_caller(pg, "alice", scopes=["scope-a", "scope-b"])
    _seed_caller(pg, "alice-key", scopes=["scope-a", "scope-c"], owner="alice")
    resp = await _call(
        router.modify_api_key_scopes,
        "alice",
        _req({"add": ["scope-b"], "remove": ["scope-c"]}, path_params={"user_id": "alice-key"}),
    )
    assert resp.status_code == 200
    assert pg.policy("alice-key")["scopes"] == ["scope-a", "scope-b"]


async def test_a_non_admin_account_changes_no_scope_of_another_principals_key(wired):
    pg, _spy = wired
    _seed_scope_routes(pg)
    _seed_caller(pg, "alice", scopes=["scope-a", "scope-b"])
    _seed_caller(pg, "bob-key", scopes=["scope-a", "scope-c"], owner="bob")
    resp = await _call(
        router.modify_api_key_scopes, "alice", _req({"remove": ["scope-c"]}, path_params={"user_id": "bob-key"})
    )
    assert resp.status_code == 403


async def test_owner_claim_immutable_on_edit(wired):
    pg, _spy = wired
    _seed_caller(pg, "admin1", scopes=["*"])
    pg.add_policy("k1", scopes=["a"], policy_data={OWNER_USER_ID_CLAIM: "bob"})
    # Changing the owner claim is rejected even for an admin.
    resp = await _call(
        router.edit_api_key,
        "admin1",
        _req({"policy_data": {OWNER_USER_ID_CLAIM: "carol"}}, path_params={"user_id": "k1"}, method="PUT"),
    )
    assert resp.status_code == 403


async def test_owner_claim_echo_accepted_on_edit(wired):
    pg, _spy = wired
    _seed_caller(pg, "admin1", scopes=["*"])
    pg.add_principal("bob")
    await api_key_lifecycle.add_user_api_key("k1", "d", ["*"], owner_user_id="bob")
    # Echoing the same owner claim back is accepted.
    resp = await _call(
        router.edit_api_key,
        "admin1",
        _req(
            {"description": "d2", "policy_data": {OWNER_USER_ID_CLAIM: "bob"}},
            path_params={"user_id": "k1"},
            method="PUT",
        ),
    )
    assert resp.status_code == 200


# -- listing filter ----------------------------------------------------------


async def test_non_admin_listing_shows_only_own(wired):
    pg, _spy = wired
    _seed_caller(pg, "alice", scopes=["read"])
    pg.add_principal("bob")
    await api_key_lifecycle.add_user_api_key("mine", "d", ["*"], owner_user_id="alice")
    await api_key_lifecycle.add_user_api_key("theirs", "d", ["*"], owner_user_id="bob")
    resp = await _call(router.list_tokens_payload, "alice", _req(method="GET"))
    users = {entry["user_id"] for entry in response_data(resp)}
    assert users == {"mine"}


async def test_a_non_admin_key_lists_the_keys_of_its_principal(wired):
    pg, _spy = wired
    _seed_caller(pg, "alice", scopes=["read"])
    pg.add_principal("bob")
    await api_key_lifecycle.add_user_api_key("alice-key", "d", ["*"], owner_user_id="alice")
    await api_key_lifecycle.add_user_api_key("alice-other", "d", ["*"], owner_user_id="alice")
    await api_key_lifecycle.add_user_api_key("theirs", "d", ["*"], owner_user_id="bob")
    resp = await _call(router.list_tokens_payload, "alice-key", _req(method="GET"))
    users = {entry["user_id"] for entry in response_data(resp)}
    assert users == {"alice-key", "alice-other"}


async def test_admin_listing_shows_all(wired):
    pg, _spy = wired
    _seed_caller(pg, "admin1", scopes=["*"])
    pg.add_principal("alice")
    pg.add_principal("bob")
    await api_key_lifecycle.add_user_api_key("mine", "d", ["*"], owner_user_id="alice")
    await api_key_lifecycle.add_user_api_key("theirs", "d", ["*"], owner_user_id="bob")
    resp = await _call(router.list_tokens_payload, "admin1", _req(method="GET"))
    users = {entry["user_id"] for entry in response_data(resp)}
    assert {"mine", "theirs"} <= users


async def test_validator_only_listing_returns_empty(wired, monkeypatch):
    # A validator-only deployment (no mint-capable provider) has no api-keys to list, so
    # the route returns {"data": []} rather than resolving a mint provider it does not
    # have. ``wired`` registers a mintable ``redis`` provider, so this test re-points the
    # chain at a validator-only provider and restores the settings in a finally.
    pg, _spy = wired
    _seed_caller(pg, "admin1", scopes=["*"])

    registry.register_identity_provider("validator", lambda _s: NoIdentityProvider())
    monkeypatch.setenv("ACCESS_CONTROL_AUTH_PROVIDERS", '["validator"]')
    reset_all_settings()
    try:
        resp = await _call(router.list_tokens_payload, "admin1", _req(method="GET"))
        assert resp.status_code == 200
        assert response_data(resp) == []
    finally:
        reset_all_settings()


# -- capabilities + roles ----------------------------------------------------


async def test_capabilities_reports_mintable(wired):
    _pg, _spy = wired
    resp = await router.get_capabilities(_req(method="GET"))
    data = response_data(resp)
    assert data["mintable"] is True
    assert data["providers"] == [{"name": "redis", "mintable": True}]


async def test_list_roles_returns_seeded_roles(wired, monkeypatch):
    from tai42_skeleton.access_control.role_surface import seed_default_roles

    pg, _spy = wired
    # The listing exposes raw base-tier jq, so it is admin-only; seed an admin caller.
    _seed_caller(pg, "admin1", scopes=["*"])
    # A shared store so the seed survives the handler's own ``role_store()`` rebuild.
    mem = MemoryVersionedStore()
    monkeypatch.setattr(versioning_module, "versioned_store", lambda: mem)
    await seed_default_roles()
    resp = await _call(router.list_roles, "admin1", _req(method="GET"))
    assert resp.status_code == 200
    data = response_data(resp)
    assert {r["name"] for r in data} == {"admin", "editor", "viewer"}
    for role in data:
        # The full RoleDefinition-shaped body: name/description/scopes + the base-tier jq
        # dimension + the editable per-tag grant map + allow_all.
        assert {"name", "description", "scopes", "condition", "grants", "allow_all", "base_tier"} <= set(role)
        assert isinstance(role["grants"], dict)
    admin = next(r for r in data if r["name"] == "admin")
    assert admin["allow_all"] is True
    assert admin["grants"] == {}


async def test_list_roles_empty_when_no_role_documents(wired, monkeypatch):
    # With no role documents in the versioned store, the route serves an empty list.
    pg, _spy = wired
    _seed_caller(pg, "admin1", scopes=["*"])
    mem = MemoryVersionedStore()
    monkeypatch.setattr(versioning_module, "versioned_store", lambda: mem)
    resp = await _call(router.list_roles, "admin1", _req(method="GET"))
    assert resp.status_code == 200
    assert response_data(resp) == []


# -- policy-administration routes are admin-only -----------------------------
#
# ``EDITOR_JQ``/``VIEWER_JQ`` admit every self-service route of the ``/api/auth/api-keys``
# subtree, but the policy version-history + rollback routes beneath it are enforced
# ADMIN-ONLY at the route level: a non-admin editor/viewer must never read another
# user's policy history (which leaks raw jq conditions) nor roll an enforced policy back.


async def test_list_policy_versions_forbidden_for_non_admin_editor(wired):
    pg, _spy = wired
    _seed_caller(pg, "editor1", scopes=["*"], condition='.request.path == "/x"')
    resp = await _call(router.list_policy_versions, "editor1", _req(path_params={"user_id": "victim"}, method="GET"))
    assert resp.status_code == 403


async def test_list_policy_versions_forbidden_for_non_admin_viewer(wired):
    pg, _spy = wired
    _seed_caller(pg, "viewer1", scopes=["*"], condition='.request.method == "GET"')
    resp = await _call(router.list_policy_versions, "viewer1", _req(path_params={"user_id": "victim"}, method="GET"))
    assert resp.status_code == 403


async def test_rollback_policy_forbidden_for_non_admin_editor(wired):
    pg, _spy = wired
    _seed_caller(pg, "editor1", scopes=["*"], condition='.request.path == "/x"')
    resp = await _call(
        router.rollback_policy, "editor1", _req({"version": 1}, path_params={"user_id": "victim"}, method="POST")
    )
    assert resp.status_code == 403


async def test_rollback_policy_forbidden_for_self_escalation(wired):
    # A non-admin may not roll back even its OWN policy (a self-escalation to a prior,
    # possibly more-privileged version).
    pg, _spy = wired
    _seed_caller(pg, "editor1", scopes=["*"], condition='.request.path == "/x"')
    resp = await _call(
        router.rollback_policy, "editor1", _req({"version": 1}, path_params={"user_id": "editor1"}, method="POST")
    )
    assert resp.status_code == 403


def _policy_body(scopes: list[str]) -> dict:
    return {
        "scopes": scopes,
        "policy_data": {},
        "condition": None,
    }


async def test_list_policy_versions_admin_succeeds(wired, monkeypatch):
    pg, _spy = wired
    mem = MemoryVersionedStore()
    monkeypatch.setattr(versioning_module, "versioned_store", lambda: mem)
    _seed_caller(pg, "admin1", scopes=["*"])
    await ac_policy_store().write("target", _policy_body(["a"]))
    resp = await _call(router.list_policy_versions, "admin1", _req(path_params={"user_id": "target"}, method="GET"))
    assert resp.status_code == 200
    assert len(response_data(resp)) == 1


async def test_rollback_policy_admin_succeeds(wired, monkeypatch):
    pg, _spy = wired
    mem = MemoryVersionedStore()
    monkeypatch.setattr(versioning_module, "versioned_store", lambda: mem)
    _seed_caller(pg, "admin1", scopes=["*"])
    # A live target policy plus two history versions; admin rolls back to version 1.
    pg.add_policy("target", scopes=["b"])
    store = ac_policy_store()
    await store.write("target", _policy_body(["a"]))
    await store.write("target", _policy_body(["b"]))
    resp = await _call(
        router.rollback_policy, "admin1", _req({"version": 1}, path_params={"user_id": "target"}, method="POST")
    )
    assert resp.status_code == 200
    assert response_data(resp)["active_version"] == 1


# -- policy-history routes 404 on a user with no policy history ---------------
#
# A user with no policy document has no version history, so both admin routes answer
# a clean 404 rather than raw-500 on a missing document.


async def test_list_policy_versions_admin_404_when_no_history(wired, monkeypatch):
    pg, _spy = wired
    _seed_caller(pg, "admin1", scopes=["*"])
    mem = MemoryVersionedStore()
    monkeypatch.setattr(versioning_module, "versioned_store", lambda: mem)
    resp = await _call(router.list_policy_versions, "admin1", _req(path_params={"user_id": "target"}, method="GET"))
    assert resp.status_code == 404


async def test_rollback_policy_admin_404_when_no_history(wired, monkeypatch):
    pg, _spy = wired
    _seed_caller(pg, "admin1", scopes=["*"])
    mem = MemoryVersionedStore()
    monkeypatch.setattr(versioning_module, "versioned_store", lambda: mem)
    resp = await _call(
        router.rollback_policy, "admin1", _req({"version": 1}, path_params={"user_id": "target"}, method="POST")
    )
    assert resp.status_code == 404
