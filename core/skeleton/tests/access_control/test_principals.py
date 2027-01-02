"""The admin-only principal-management operations.

Covers create (row + role, id defaulting, duplicate 409, unknown role 400), list, update
(display name for any kind, disabled through the single writer), delete (revokes owned keys
+ row), and the fences a disable/delete passes: the ownership fences — a delete is refused
(409) when any login-owning provider keeps a login record for the principal, a disable when a
login-attaching provider holds its credential, each routing to that provider's member actions
on the Members page — and the last-admin guard (the last enabled admin principal cannot be
disabled or deleted). A principal whose login record a provider keeps but whose credential
lives elsewhere is disabled here and refused on delete; a hand-provisioned OIDC human — no
provider claims it — is disabled and deleted here like any un-owned principal. Also the
not-found 404s and the admin fence on every door.
"""

from __future__ import annotations

from datetime import datetime

import pytest
from pydantic import ValidationError
from tai42_contract.access_control.models import AccessPolicy
from tests._fakes.person_limits import MemoryPersonLimits, install_person_limits
from tests._route_door import TEST_ROUTES_DOOR

from tai42_skeleton.access_control import (
    api_key_lifecycle,
    management,
    policy_version,
    principal_lifecycle,
    role_apply,
    roles,
)
from tai42_skeleton.access_control.owed_completions import OwnedKeysNotRevokedError
from tai42_skeleton.access_control.policy import policy_enforcer
from tai42_skeleton.access_control.role_apply import apply_role
from tai42_skeleton.access_control.role_surface import seed_default_roles
from tai42_skeleton.access_control.settings import AccessControlSettings
from tai42_skeleton.access_control.standing import (
    StandingDenied,
    StandingDenyReason,
    account_anchor,
    resolve_standing,
)
from tai42_skeleton.access_control.user import DeploymentPrincipalRemovalError
from tai42_skeleton.access_control.write_audience import Addressee
from tai42_skeleton.app.route_registry.scan import _SpecApp
from tai42_skeleton.channels import notifications_sink
from tai42_skeleton.channels.notifications_sink import read_notifications, record_notification
from tai42_skeleton.media_formats.referees import media_conversion_referee
from tai42_skeleton.operations import principals as principals_ops
from tai42_skeleton.operations._authority import Caller
from tai42_skeleton.operations.adapter import register_operation_route
from tai42_skeleton.operations.decorator import operation_metadata_of
from tai42_skeleton.operations.errors import BadRequestError, ConflictError, ForbiddenError, NotFoundError
from tai42_skeleton.operations.limits.store import PersonLimitsOverride
from tai42_skeleton.versioning import store as versioning_module

from .._fakes.access_control_gate import set_access_control
from .._fakes.caller_identity import bound_caller_identity
from .._fakes.media_conversions import conversion, serve_conversions
from .._fakes.memory_versioned_store import MemoryVersionedStore
from .._fakes.resolved_caller import resolve_caller_as_admin, resolve_caller_as_editor
from .._http_requests import json_request
from .._http_responses import response_data, response_json
from .conftest import FakeAccessControlPg, FakeRedis, SpyApiKeyProvider

pytestmark = pytest.mark.usefixtures("process_app_bound")

_LAST_ADMIN_TEXT = "the last enabled admin principal cannot be demoted, disabled or deleted"


class _FakeLoginProvider:
    """A login-owning provider stand-in: ``has_login`` is true for the ids it holds.

    The door reads this through the monkeypatched ``_login_owning_providers`` /
    ``_login_attaching_providers`` seams, so a test models "a provider that holds this
    principal's login" by adding the id, and "a provider present but not this principal's
    owner" (a hand-provisioned OIDC human) by leaving it out.
    """

    def __init__(self, logins: set[str]) -> None:
        self._logins = logins

    async def has_login(self, user_id: str) -> bool:
        return user_id in self._logins


@pytest.fixture
def mem() -> MemoryVersionedStore:
    return MemoryVersionedStore()


@pytest.fixture(autouse=True)
def _wire_versioned_store(monkeypatch, mem: MemoryVersionedStore) -> None:
    monkeypatch.setattr(versioning_module, "versioned_store", lambda: mem)


@pytest.fixture(autouse=True)
def _claiming_providers(monkeypatch) -> tuple[set[str], set[str]]:
    """Two registered providers whose claimed ids the test controls.

    ``accounts`` holds a credential (a login-attaching provider): it is asked before a delete
    AND before a disable. ``records`` keeps login records only (a login-owning provider that
    attaches nothing): it is asked before a delete alone. Both default to claiming nothing, so a
    principal is un-owned (a service principal, a hand-provisioned OIDC human, the keys-only
    owner) unless a test adds its id.
    """
    credentials: set[str] = set()
    records: set[str] = set()
    attaching = _FakeLoginProvider(credentials)
    owning = _FakeLoginProvider(records)
    monkeypatch.setattr(
        principals_ops, "_login_owning_providers", lambda: [("accounts", attaching), ("records", owning)]
    )
    monkeypatch.setattr(principals_ops, "_login_attaching_providers", lambda: [("accounts", attaching)])
    return credentials, records


@pytest.fixture
def login_provider(_claiming_providers: tuple[set[str], set[str]]) -> set[str]:
    """The ids the login-attaching provider (``accounts``) claims."""
    return _claiming_providers[0]


@pytest.fixture
def record_owner(_claiming_providers: tuple[set[str], set[str]]) -> set[str]:
    """The ids the login-owning, non-attaching provider (``records``) claims."""
    return _claiming_providers[1]


@pytest.fixture
def admin_caller(monkeypatch) -> None:
    resolve_caller_as_admin(monkeypatch, principals_ops)


@pytest.fixture
def non_admin_caller(monkeypatch) -> None:
    resolve_caller_as_editor(monkeypatch, principals_ops)


async def _seed_roles(pg: FakeAccessControlPg) -> None:
    await seed_default_roles()


async def test_create_principal_creates_row_and_applies_role(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, admin_caller
) -> None:
    await _seed_roles(pg)
    row = await principals_ops.create_principal(user_id="svc", kind="service", display_name="A Service", role="editor")
    assert row.user_id == "svc"
    assert row.kind == "service"
    assert row.display_name == "A Service"
    assert row.created_by == "admin1"  # the admin who created it
    assert pg.principal("svc") is not None
    # The role landed on the principal's own policy row.
    assert pg.policy("svc") is not None


@pytest.mark.parametrize("user_id", [".", "..", "ci\\runner", "ci\nrunner", "ci\x7frunner"])
def test_the_create_refuses_an_id_no_principal_s_address_can_carry(user_id: str) -> None:
    with pytest.raises(ValidationError, match="user_id"):
        principals_ops.PrincipalCreate(user_id=user_id, kind="service", display_name="S", role="editor")


@pytest.mark.parametrize(
    "user_id",
    [
        None,
        "ci-runner",
        "ci runner",
        "ci%2Frunner",
        "auth0|42",
        "a@b.example",
        "né",
        "ci/runner",
        "idp:https://issuer.example/:sub",
    ],
)
def test_the_create_takes_an_id_a_principal_s_address_carries(user_id: str | None) -> None:
    created = principals_ops.PrincipalCreate(user_id=user_id, kind="service", display_name="S", role="editor")
    assert created.user_id == user_id


async def test_the_create_route_answers_a_4xx_naming_an_id_its_routes_cannot_carry(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, admin_caller
) -> None:
    await _seed_roles(pg)
    create = register_operation_route(
        _SpecApp(),
        operation_metadata_of(principals_ops.create_principal),
        path="/api/auth/principals",
        method="POST",
        action="fenced",
        door=TEST_ROUTES_DOOR.name,
    )
    body = {"user_id": "..", "kind": "service", "display_name": "S", "role": "editor"}
    refused = await create(json_request("POST", "/api/auth/principals", body=body))
    assert refused.status_code == 422
    assert "user_id" in bytes(refused.body).decode()
    assert pg.principal("..") is None


async def test_a_key_left_over_from_a_removed_principal_does_not_work_for_one_created_under_its_id(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, admin_caller, monkeypatch
) -> None:
    await _seed_roles(pg)
    await principals_ops.create_principal(user_id="a", kind="service", display_name="A", role="editor")
    await principals_ops.create_principal(user_id="b", kind="service", display_name="B", role="editor")
    await api_key_lifecycle.add_user_api_key("a-key", "machine", ["*"], owner_user_id="a")
    await api_key_lifecycle.add_user_api_key("b-key", "machine", ["*"], owner_user_id="b")

    async def down(_user_id: str) -> None:
        raise ConnectionError("key store down")

    with monkeypatch.context() as revocation:
        revocation.setattr(principal_lifecycle, "revoke_owned_keys", down)
        with pytest.raises(OwnedKeysNotRevokedError):
            await principals_ops.delete_principal(user_id="a")
    assert pg.policy("a-key") is not None

    await principals_ops.create_principal(user_id="a", kind="service", display_name="Another", role="editor")

    assert pg.policy("a-key") is None
    assert pg.policy("b-key") is not None


async def test_what_was_bound_to_a_removed_principal_does_not_run_as_one_created_under_its_id(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, admin_caller
) -> None:
    await _seed_roles(pg)
    enforcer = policy_enforcer(AccessControlSettings())
    await principals_ops.create_principal(user_id="a", kind="service", display_name="A", role="editor")
    bound = account_anchor(AccessPolicy(**pg.policy_body("a")))
    await principals_ops.update_principal(user_id="a", role="viewer")
    await resolve_standing(enforcer, "a", version=1, verified_claims=None, bound_fingerprint=bound)

    await principals_ops.delete_principal(user_id="a")
    await principals_ops.create_principal(user_id="a", kind="service", display_name="Another", role="editor")

    for left_over in (bound, ""):
        with pytest.raises(StandingDenied) as denied:
            await resolve_standing(enforcer, "a", version=2, verified_claims=None, bound_fingerprint=left_over)
        assert denied.value.reason is StandingDenyReason.FINGERPRINT_MISMATCH


async def test_a_removed_principal_s_cached_standing_ends_though_its_keys_revocation_failed(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, admin_caller, monkeypatch
) -> None:
    await _seed_roles(pg)
    await principals_ops.create_principal(user_id="a", kind="service", display_name="A", role="editor")
    bumped: list[bool] = []

    async def bump() -> None:
        bumped.append(pg.principal("a") is None)

    async def down(_user_id: str) -> None:
        raise ConnectionError("key store down")

    monkeypatch.setattr(policy_version, "bump_policy_version", bump)
    monkeypatch.setattr(principal_lifecycle, "revoke_owned_keys", down)
    with pytest.raises(OwnedKeysNotRevokedError, match="its owned keys are not all revoked: key store down"):
        await principals_ops.delete_principal(user_id="a")
    assert bumped == [True]


async def test_the_create_route_answers_a_503_marked_as_owing_its_completion(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, admin_caller, monkeypatch
) -> None:
    await _seed_roles(pg)

    async def down() -> None:
        raise ConnectionError("redis down")

    monkeypatch.setattr(policy_version, "bump_policy_version", down)
    create = register_operation_route(
        _SpecApp(),
        operation_metadata_of(principals_ops.create_principal),
        path="/api/auth/principals",
        method="POST",
        action="fenced",
        door=TEST_ROUTES_DOOR.name,
    )

    body = {"user_id": "n", "kind": "service", "display_name": "N", "role": "viewer"}
    response = await create(json_request("POST", "/api/auth/principals", body=body))

    assert response.status_code == 503
    assert response_json(response) == {
        "error": "principal n was created with the role viewer; its enforcement is not yet refreshed: redis down",
        "completion_owed": True,
    }
    assert pg.principal("n") is not None


async def test_create_principal_mints_an_id_when_absent(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, admin_caller
) -> None:
    await _seed_roles(pg)
    row = await principals_ops.create_principal(user_id=None, kind="human", display_name="H", role="viewer")
    assert row.user_id.startswith("usr-")
    assert pg.principal(row.user_id) is not None


async def test_create_duplicate_principal_is_409(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, admin_caller
) -> None:
    await _seed_roles(pg)
    pg.add_principal("svc", kind="service", display_name="X")
    with pytest.raises(ConflictError, match="already exists"):
        await principals_ops.create_principal(user_id="svc", kind="service", display_name="X", role="editor")


async def test_a_created_principal_reads_no_notification_left_under_its_id(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, admin_caller, sink_redis
) -> None:
    await _seed_roles(pg)
    await record_notification("for the former", address=Addressee(principal="bob", kind="human"))
    assert len(await read_notifications("bob", deployment_wide=False)) == 1

    await principals_ops.create_principal(user_id="bob", kind="human", display_name="B", role="viewer")

    assert await read_notifications("bob", deployment_wide=False) == []


async def test_a_refused_create_keeps_the_feed_of_the_principal_or_key_that_bears_the_id(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, admin_caller, sink_redis
) -> None:
    await _seed_roles(pg)
    pg.add_principal("owner", kind="human", display_name="O")
    pg.add_policy("owner", scopes=["*"])
    await api_key_lifecycle.add_user_api_key("key-1", "d", ["*"], owner_user_id="owner")
    await record_notification("by the key", address=Addressee(principal="owner", kind="human"), key="key-1")

    for taken in ("owner", "key-1"):
        with pytest.raises(ConflictError):
            await principals_ops.create_principal(user_id=taken, kind="human", display_name="T", role="viewer")
        assert len(await read_notifications(taken, deployment_wide=False)) == 1


async def test_a_create_whose_feed_delete_fails_fails_with_nothing_written(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, admin_caller, monkeypatch
) -> None:
    async def down(_identity: str) -> None:
        raise ConnectionError("feed store down")

    await _seed_roles(pg)
    monkeypatch.setattr(notifications_sink, "remove_identity_feed", down)
    with pytest.raises(ConnectionError, match="feed store down"):
        await principals_ops.create_principal(user_id="bob", kind="human", display_name="B", role="viewer")


async def test_create_principal_while_a_session_of_the_id_stands_is_409(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, admin_caller
) -> None:
    await _seed_roles(pg)
    pg.session_owners.add("bob")
    with pytest.raises(ConflictError) as refused:
        await principals_ops.create_principal(user_id="bob", kind="human", display_name="B", role="viewer")
    assert refused.value.message == "principal 'bob' was removed and its end is not yet complete"

    pg.session_owners.clear()
    await principals_ops.create_principal(user_id="bob", kind="human", display_name="B", role="viewer")


async def test_create_principal_over_a_minted_key_id_is_409(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, admin_caller
) -> None:
    # The id is already in use by an api key: the door answers the 409 its docstring
    # promises for a duplicate id, and the key's policy is left as minted.
    await _seed_roles(pg)
    pg.add_principal("owner", kind="human", display_name="O")
    pg.add_policy("owner", scopes=["*"])
    await api_key_lifecycle.add_user_api_key("key-1", "d", ["*"], owner_user_id="owner")
    key_body = pg.policy_body("key-1")
    with pytest.raises(ConflictError) as exc:
        await principals_ops.create_principal(user_id="key-1", kind="service", display_name="K", role="editor")
    assert exc.value.message == "user id 'key-1' is an api key's id; a role is assigned to a principal, never to a key"
    assert pg.principal("key-1") is None
    assert pg.policy_body("key-1") == key_body


async def test_create_principal_with_the_deployment_id_is_refused(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, admin_caller
) -> None:
    # The deployment's id names the principal every access-control-off act binds and every seeded
    # record's owner: a principal created under it would own those records.
    await _seed_roles(pg)
    with pytest.raises(ConflictError) as exc:
        await principals_ops.create_principal(user_id="deployment", kind="human", display_name="D", role="editor")
    assert exc.value.message == "principal id 'deployment' is the deployment's own; choose another id"
    assert pg.principal("deployment") is None
    assert pg.policy("deployment") is None


@pytest.mark.parametrize("user_id", ["system:cancel", "system:expiry", "system:"])
async def test_create_principal_in_the_platform_s_provenance_namespace_is_refused(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, admin_caller, user_id: str
) -> None:
    # An answer's provenance names the platform where it names no principal: a principal under such an id would have
    # its own answers read as the platform's expiry or cancel.
    await _seed_roles(pg)
    with pytest.raises(ConflictError) as exc:
        await principals_ops.create_principal(user_id=user_id, kind="human", display_name="S", role="editor")
    assert exc.value.message == f"user id {user_id!r} lies in the platform's reserved 'system:' namespace"
    assert pg.principal(user_id) is None
    assert pg.policy(user_id) is None


async def test_create_unknown_role_is_400_and_writes_nothing(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, admin_caller
) -> None:
    await _seed_roles(pg)
    with pytest.raises(BadRequestError, match="unknown role"):
        await principals_ops.create_principal(user_id="svc", kind="service", display_name="X", role="ghost")
    # The role is read before any write, so an unknown role leaves no principal row.
    assert pg.principal("svc") is None


async def test_list_principals(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, admin_caller
) -> None:
    pg.add_principal("a", display_name="A")
    pg.add_principal("b", display_name="B")
    rows = await principals_ops.list_principals()
    assert {r.user_id for r in rows.root} == {"a", "b"}


async def test_the_display_names_are_every_principals_and_none_with_access_control_off(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    pg.add_principal("a", display_name="A")
    pg.add_principal("b", display_name="B")
    assert await management.principal_display_names() == {"a": "A", "b": "B"}
    set_access_control(monkeypatch, enable=False)
    assert await management.principal_display_names() == {}


async def test_the_listing_carries_each_principal_s_role(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, admin_caller
) -> None:
    await _seed_roles(pg)
    pg.add_principal("adm", kind="service", display_name="Adm")
    pg.add_policy("adm", scopes=["*"])
    pg.add_principal("ed", kind="human", display_name="Ed")
    await apply_role("ed", "editor")
    pg.add_principal("raw", kind="service", display_name="Raw")
    pg.add_policy("raw", scopes=["read"])

    rows = await principals_ops.list_principals()

    assert {(r.user_id, r.role) for r in rows.root} == {("adm", "admin"), ("ed", "editor"), ("raw", None)}


async def test_the_listing_reads_the_roles_in_one_query(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, admin_caller, monkeypatch
) -> None:
    pg.add_principal("a", display_name="A")
    pg.add_principal("b", display_name="B")
    reads: list[list[str]] = []
    read_roles = roles.principal_roles

    async def counted(user_ids: list[str]) -> dict[str, str | None]:
        reads.append(list(user_ids))
        return await read_roles(user_ids)

    monkeypatch.setattr(roles, "principal_roles", counted)

    await principals_ops.list_principals()

    assert [sorted(ids) for ids in reads] == [["a", "b"]]


async def test_update_display_name(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, admin_caller
) -> None:
    pg.add_principal("a", display_name="Old")
    pg.add_policy("a", scopes=["read"])
    row = await principals_ops.update_principal(user_id="a", display_name="New")
    assert row.display_name == "New"


async def test_update_disabled_flips_both_homes(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, admin_caller
) -> None:
    # An admin principal with a co-admin present, so the last-admin guard does not fire and
    # the disabled flip's both-home mechanics are what is under test.
    pg.add_principal("a", kind="service", display_name="A")
    pg.add_policy("a", scopes=["*"])
    pg.add_principal("co", kind="service", display_name="Co")
    pg.add_policy("co", scopes=["*"])
    row = await principals_ops.update_principal(user_id="a", disabled=True)
    assert row.disabled is True
    # The enforcement projection on the policy row moves with the authoritative column.
    assert pg.policy_body("a")["policy_data"]["disabled"] is True
    await principals_ops.update_principal(user_id="a", disabled=False)
    assert "disabled" not in pg.policy_body("a")["policy_data"]


async def test_update_nothing_is_400(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, admin_caller
) -> None:
    pg.add_principal("a", display_name="A")
    with pytest.raises(BadRequestError) as refused:
        await principals_ops.update_principal(user_id="a")
    assert str(refused.value) == "nothing to change: provide 'display_name', 'disabled' and/or 'role'"


async def test_update_missing_principal_is_404(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, admin_caller
) -> None:
    with pytest.raises(NotFoundError, match="not found"):
        await principals_ops.update_principal(user_id="ghost", display_name="X")


async def test_update_disabled_on_a_login_owned_principal_is_409(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, admin_caller, login_provider: set[str]
) -> None:
    # A provider holds this principal's credential, so its disabled state lives with that
    # provider and changes through its member actions.
    pg.add_principal("h", kind="human", display_name="H")
    pg.add_policy("h", scopes=["*"])
    login_provider.add("h")
    with pytest.raises(ConflictError) as caught:
        await principals_ops.update_principal(user_id="h", disabled=True)
    assert str(caught.value) == (
        "principal 'h' is managed through the 'accounts' accounts provider that owns its login; disable or enable "
        "it through that provider's member actions on the Members page, not through this door"
    )
    # Nothing flipped on either home.
    assert pg.principal("h")["disabled"] is False
    assert "disabled" not in pg.policy_body("h")["policy_data"]


async def test_update_disabled_on_an_oidc_human_flips_both_homes(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, admin_caller
) -> None:
    # An OIDC-provisioned human: a human principal no attaching provider claims (login lives
    # at the issuer). The principals door disables it directly, both homes updated. A
    # co-admin keeps it clear of the last-admin guard.
    pg.add_principal("oidc:idp:sub", kind="human", display_name="H")
    pg.add_policy("oidc:idp:sub", scopes=["*"])
    pg.add_principal("co", kind="service", display_name="Co")
    pg.add_policy("co", scopes=["*"])
    row = await principals_ops.update_principal(user_id="oidc:idp:sub", disabled=True)
    assert row.disabled is True
    assert pg.principal("oidc:idp:sub")["disabled"] is True
    assert pg.policy_body("oidc:idp:sub")["policy_data"]["disabled"] is True


async def test_update_human_display_name_is_allowed(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, admin_caller, login_provider: set[str]
) -> None:
    # A display-name edit is accepted for any kind, even a login-owned human — no ownership
    # or last-admin fence guards a rename.
    pg.add_principal("h", kind="human", display_name="Old")
    pg.add_policy("h", scopes=["*"])
    login_provider.add("h")
    row = await principals_ops.update_principal(user_id="h", display_name="New")
    assert row.display_name == "New"


async def test_delete_login_owned_principal_is_409(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, admin_caller, login_provider: set[str]
) -> None:
    # A provider owns this principal's login, so it is removed through that provider's member
    # actions, not this door.
    pg.add_principal("h", kind="human", display_name="H")
    pg.add_policy("h", scopes=["*"])
    login_provider.add("h")
    with pytest.raises(ConflictError) as caught:
        await principals_ops.delete_principal(user_id="h")
    assert str(caught.value) == (
        "principal 'h' is managed through the 'accounts' accounts provider that owns its login; remove it through "
        "that provider's member actions on the Members page, not through this door"
    )
    assert pg.principal("h") is not None


async def test_delete_principal_whose_login_record_a_provider_keeps_is_409(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, admin_caller, record_owner: set[str]
) -> None:
    # A provider keeps a login record for this principal but holds no credential (a login
    # attached at an external issuer): the delete is refused, so the record never outlives the
    # principal; the provider's member actions remove both.
    pg.add_principal("oidc:idp:att", kind="human", display_name="H")
    pg.add_policy("oidc:idp:att", scopes=["*"])
    pg.add_principal("co", kind="service", display_name="Co")
    pg.add_policy("co", scopes=["*"])
    record_owner.add("oidc:idp:att")
    with pytest.raises(ConflictError) as caught:
        await principals_ops.delete_principal(user_id="oidc:idp:att")
    assert str(caught.value) == (
        "principal 'oidc:idp:att' is managed through the 'records' accounts provider that owns its login; remove it "
        "through that provider's member actions on the Members page, not through this door"
    )
    assert pg.principal("oidc:idp:att") is not None
    assert pg.policy("oidc:idp:att") is not None


async def test_update_disabled_on_a_principal_whose_login_record_a_provider_keeps_flips_both_homes(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, admin_caller, record_owner: set[str]
) -> None:
    # The provider keeps a record but no credential, so no disabled state of its own: the
    # principals door disables the principal directly, both homes updated, and re-enables it.
    pg.add_principal("oidc:idp:att", kind="human", display_name="H")
    pg.add_policy("oidc:idp:att", scopes=["*"])
    pg.add_principal("co", kind="service", display_name="Co")
    pg.add_policy("co", scopes=["*"])
    record_owner.add("oidc:idp:att")
    row = await principals_ops.update_principal(user_id="oidc:idp:att", disabled=True)
    assert row.disabled is True
    assert pg.principal("oidc:idp:att")["disabled"] is True
    assert pg.policy_body("oidc:idp:att")["policy_data"]["disabled"] is True
    row = await principals_ops.update_principal(user_id="oidc:idp:att", disabled=False)
    assert row.disabled is False


async def test_delete_oidc_human_is_allowed(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, admin_caller
) -> None:
    # An OIDC-provisioned human with a co-admin present is deleted through the principals
    # door: both the policy row and the principal row go.
    pg.add_principal("oidc:idp:sub", kind="human", display_name="H")
    pg.add_policy("oidc:idp:sub", scopes=["*"])
    pg.add_principal("co", kind="service", display_name="Co")
    pg.add_policy("co", scopes=["*"])
    result = await principals_ops.delete_principal(user_id="oidc:idp:sub")
    assert result == {"user_id": "oidc:idp:sub", "deleted": True}
    assert pg.principal("oidc:idp:sub") is None
    assert pg.policy("oidc:idp:sub") is None


async def test_delete_principal_removes_its_person_limits_row(
    pg: FakeAccessControlPg,
    provider: SpyApiKeyProvider,
    redis: FakeRedis,
    admin_caller,
    person_limits: MemoryPersonLimits,
) -> None:
    # A human principal no provider claims is its own person: its override goes with it.
    pg.add_principal("hand", kind="human", display_name="H")
    pg.add_policy("hand", scopes=["*"])
    pg.add_principal("co", kind="service", display_name="Co")
    pg.add_policy("co", scopes=["*"])
    person_limits.rows["hand"] = PersonLimitsOverride(max_open_sessions=2)
    await principals_ops.delete_principal(user_id="hand")
    assert person_limits.removed == ["hand"]
    assert "hand" not in person_limits.rows


class _FailingRemoval(MemoryPersonLimits):
    """The overrides, their removal failing while ``fault`` is set."""

    def __init__(self) -> None:
        super().__init__()
        self.fault: Exception | None = None

    async def remove(self, person: str, *, conn: object | None = None) -> None:
        if self.fault is not None:
            raise self.fault
        await super().remove(person, conn=conn)


async def test_a_failed_override_removal_keeps_the_principal_and_a_retry_removes_both(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, admin_caller, monkeypatch
) -> None:
    person_limits = _FailingRemoval()
    install_person_limits(monkeypatch, person_limits)
    pg.add_principal("hand", kind="human", display_name="H")
    pg.add_policy("hand", scopes=["*"])
    pg.add_principal("co", kind="service", display_name="Co")
    pg.add_policy("co", scopes=["*"])
    person_limits.rows["hand"] = PersonLimitsOverride(max_open_sessions=2)
    person_limits.fault = ConnectionError("connection lost")
    with pytest.raises(ConnectionError):
        await principals_ops.delete_principal(user_id="hand")
    assert pg.principal("hand") is not None
    assert pg.policy("hand") is not None
    assert person_limits.rows["hand"] == PersonLimitsOverride(max_open_sessions=2)

    person_limits.fault = None
    assert await principals_ops.delete_principal(user_id="hand") == {"user_id": "hand", "deleted": True}
    assert pg.principal("hand") is None
    assert "hand" not in person_limits.rows


async def test_a_refused_delete_keeps_the_person_limits_row(
    pg: FakeAccessControlPg,
    provider: SpyApiKeyProvider,
    redis: FakeRedis,
    admin_caller,
    login_provider: set[str],
    person_limits: MemoryPersonLimits,
) -> None:
    pg.add_principal("h", kind="human", display_name="H")
    pg.add_policy("h", scopes=["*"])
    login_provider.add("h")
    person_limits.rows["h"] = PersonLimitsOverride(max_agents=3)
    with pytest.raises(ConflictError):
        await principals_ops.delete_principal(user_id="h")
    assert person_limits.removed == []
    assert person_limits.rows["h"] == PersonLimitsOverride(max_agents=3)


def _add_conversions(pg: FakeAccessControlPg) -> list[dict]:
    """One conversion for everyone, one of ``h``'s own and one of ``co``'s; returns the rows."""
    for owner, tool in ((None, "reader"), ("h", "scan"), ("co", "scan")):
        pg.add_conversion(owner, tool)
    return list(pg.conversions)


def _add_two_administrators(pg: FakeAccessControlPg) -> None:
    for user_id in ("h", "co"):
        pg.add_principal(user_id, kind="human")
        pg.add_policy(user_id, scopes=["*"])


async def test_a_removed_principal_s_own_conversions_go_and_every_other_stands(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, admin_caller
) -> None:
    _add_two_administrators(pg)
    everyones, _own, anothers = _add_conversions(pg)
    await principals_ops.delete_principal(user_id="h")
    assert pg.principal("h") is None
    assert pg.conversions == [everyones, anothers]


async def test_an_accounts_provider_s_removal_takes_the_principal_s_own_conversions(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis
) -> None:
    _add_two_administrators(pg)
    everyones, _own, anothers = _add_conversions(pg)
    await principal_lifecycle.SkeletonAccountsAdminServices().remove_policy("h", None)
    assert pg.principal("h") is None
    assert pg.conversions == [everyones, anothers]


async def test_a_failed_removal_of_the_own_conversions_keeps_the_principal(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, admin_caller
) -> None:
    _add_two_administrators(pg)
    standing = _add_conversions(pg)
    pg.fault = ("DELETE FROM media_conversions", ConnectionError("connection lost"))
    with pytest.raises(ConnectionError):
        await principals_ops.delete_principal(user_id="h")
    assert pg.principal("h") is not None
    assert pg.policy("h") is not None
    assert pg.conversions == standing


async def test_a_refused_removal_keeps_the_own_conversions(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, admin_caller
) -> None:
    pg.add_principal("h", kind="human")
    pg.add_policy("h", scopes=["*"])
    standing = _add_conversions(pg)
    with pytest.raises(ConflictError, match=_LAST_ADMIN_TEXT):
        await principals_ops.delete_principal(user_id="h")
    assert pg.conversions == standing


async def test_a_disabled_principal_keeps_its_own_conversions(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, admin_caller
) -> None:
    _add_two_administrators(pg)
    standing = _add_conversions(pg)
    assert (await principals_ops.update_principal(user_id="h", disabled=True)).disabled is True
    assert pg.conversions == standing


async def test_a_disabled_principal_s_own_conversions_hold_no_tool_until_it_is_enabled_again(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, admin_caller, monkeypatch
) -> None:
    _add_two_administrators(pg)
    serve_conversions(monkeypatch, conversion("h", "scan"))

    async def told_to_the_other() -> list[str]:
        with bound_caller_identity("co"):
            answer = await media_conversion_referee(frozenset({"scan"}))
        return [holder.summary for holder in answer.get("scan", [])]

    held = ["1 conversion of others uses 'scan'; only they can remove it"]
    assert await told_to_the_other() == held
    await principals_ops.update_principal(user_id="h", disabled=True)
    assert await told_to_the_other() == []
    await principals_ops.update_principal(user_id="h", disabled=False)
    assert await told_to_the_other() == held


async def test_delete_service_principal_revokes_owned_keys(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, admin_caller
) -> None:
    pg.add_principal("a", kind="service", display_name="A")
    await management.access_control_store().create_policy("a", [])
    await api_key_lifecycle.add_user_api_key("a-key", "machine", ["*"], owner_user_id="a")
    result = await principals_ops.delete_principal(user_id="a")
    assert result == {"user_id": "a", "deleted": True}
    assert "a-key" not in provider.identities  # owned key revoked
    assert pg.principal("a") is None
    assert pg.policy("a") is None


async def test_delete_the_deployment_s_own_principal_is_409_and_removes_nothing(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, admin_caller
) -> None:
    await _seed_roles(pg)
    await principal_lifecycle.seed_deployment_principal("editor")
    with pytest.raises(ConflictError) as exc:
        await principals_ops.delete_principal(user_id="deployment")
    assert exc.value.message == "principal 'deployment' is the deployment's own and cannot be removed"
    assert pg.principal("deployment") is not None
    assert pg.policy("deployment") is not None


async def test_an_accounts_provider_s_removal_of_the_deployment_s_own_principal_is_refused(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis
) -> None:
    await _seed_roles(pg)
    await principal_lifecycle.seed_deployment_principal("editor")
    with pytest.raises(DeploymentPrincipalRemovalError):
        await principal_lifecycle.SkeletonAccountsAdminServices().remove_policy("deployment", None)
    assert pg.principal("deployment") is not None
    assert pg.policy("deployment") is not None


async def test_a_principal_created_by_an_administrator_s_key_names_the_administrator(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, monkeypatch
) -> None:
    await _seed_roles(pg)
    key = Caller(caller_id="admin1-key", policy=AccessPolicy(scopes=["*"]), is_admin=True, owner_claim="admin1")

    async def by_key() -> Caller:
        return key

    monkeypatch.setattr(principals_ops, "resolve_caller", by_key)
    row = await principals_ops.create_principal(user_id="svc", kind="service", display_name="S", role="editor")
    assert row.created_by == "admin1"


async def test_delete_missing_principal_is_404(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, admin_caller
) -> None:
    with pytest.raises(NotFoundError, match="not found"):
        await principals_ops.delete_principal(user_id="ghost")


async def test_disable_last_enabled_admin_is_409(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, admin_caller
) -> None:
    # The only enabled admin principal (a service principal here): disabling it would strand
    # the deployment with no admin.
    pg.add_principal("a", kind="service", display_name="A")
    pg.add_policy("a", scopes=["*"])
    with pytest.raises(ConflictError) as refused:
        await principals_ops.update_principal(user_id="a", disabled=True)
    assert str(refused.value) == _LAST_ADMIN_TEXT
    assert pg.principal("a")["disabled"] is False


async def test_delete_last_enabled_admin_service_is_409(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, admin_caller
) -> None:
    pg.add_principal("a", kind="service", display_name="A")
    pg.add_policy("a", scopes=["*"])
    with pytest.raises(ConflictError) as refused:
        await principals_ops.delete_principal(user_id="a")
    assert str(refused.value) == _LAST_ADMIN_TEXT
    assert pg.principal("a") is not None


async def test_delete_last_enabled_admin_human_is_409(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, admin_caller
) -> None:
    # An OIDC human that is the last enabled admin: the same guard fires, whatever the kind.
    pg.add_principal("oidc:idp:sub", kind="human", display_name="H")
    pg.add_policy("oidc:idp:sub", scopes=["*"])
    with pytest.raises(ConflictError, match="last enabled admin"):
        await principals_ops.delete_principal(user_id="oidc:idp:sub")
    assert pg.principal("oidc:idp:sub") is not None


async def test_delete_non_admin_only_principal_is_allowed(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, admin_caller
) -> None:
    # The last-admin guard concerns ADMINS only: a non-admin principal is deletable even as
    # the only remaining principal.
    pg.add_principal("n", kind="service", display_name="N")
    pg.add_policy("n", scopes=["read"])
    result = await principals_ops.delete_principal(user_id="n")
    assert result == {"user_id": "n", "deleted": True}
    assert pg.principal("n") is None


async def test_double_delete_second_is_404(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, admin_caller
) -> None:
    # Sequential proof of the double-delete outcome the ROW-LEVEL delete rowcount decides
    # over real Postgres: the first delete wins, the second re-reads under the guard, finds
    # the row gone, and 404s loudly (never a silent second success). A co-admin keeps both
    # deletes clear of the last-admin guard.
    pg.add_principal("a", kind="service", display_name="A")
    pg.add_policy("a", scopes=["read"])
    pg.add_principal("co", kind="service", display_name="Co")
    pg.add_policy("co", scopes=["*"])
    assert await principals_ops.delete_principal(user_id="a") == {"user_id": "a", "deleted": True}
    with pytest.raises(NotFoundError, match="not found"):
        await principals_ops.delete_principal(user_id="a")


async def test_last_admin_refusal_is_atomic_no_partial_write(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, admin_caller
) -> None:
    # The last enabled admin: the refusal must fire INSIDE the advisory-locked guard
    # transaction, BEFORE any row is touched, so no partial write escapes. The fake records
    # every statement in order; asserting the advisory lock was taken but neither the DELETE
    # nor the disabled UPDATE ever ran proves the count precedes — and short-circuits — the
    # mutation, and the guard's snapshot rollback leaves both rows intact.
    pg.add_principal("a", kind="service", display_name="A")
    pg.add_policy("a", scopes=["*"])
    with pytest.raises(ConflictError, match="last enabled admin"):
        await principals_ops.delete_principal(user_id="a")
    assert any(s.startswith("SELECT pg_advisory_xact_lock") for s in pg.executed)
    assert not any(s.startswith("DELETE FROM access_control_principals") for s in pg.executed)
    assert not any(s.startswith("DELETE FROM access_control_policies") for s in pg.executed)
    assert pg.principal("a") is not None
    assert pg.policy("a") is not None


@pytest.mark.parametrize(
    "call",
    [
        lambda: principals_ops.list_principals(),
        lambda: principals_ops.create_principal(user_id="x", kind="service", display_name="X", role="editor"),
        lambda: principals_ops.update_principal(user_id="x", display_name="X"),
        lambda: principals_ops.delete_principal(user_id="x"),
    ],
)
async def test_principals_doors_are_admin_only(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, non_admin_caller, call
) -> None:
    with pytest.raises(ForbiddenError, match="administrators"):
        await call()


async def test_principals_routes_serialize_created_at_over_http(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, admin_caller
) -> None:
    """The list/create/update routes answer 200 with a JSON-native ISO ``created_at``.

    Driven through the route adapter — the seam that JSON-encodes the response body — so the
    principal's timezone-aware ``created_at`` reaches the wire as an ISO-8601 string, which
    the JSON encoder cannot do for a raw ``datetime``.
    """
    await _seed_roles(pg)
    pg.add_principal("seed", kind="service", display_name="Seed")
    pg.add_policy("seed", scopes=["read"])

    list_handler = register_operation_route(
        _SpecApp(),
        operation_metadata_of(principals_ops.list_principals),
        path="/api/auth/principals",
        method="GET",
        action="secret",
        door=TEST_ROUTES_DOOR.name,
    )
    create_handler = register_operation_route(
        _SpecApp(),
        operation_metadata_of(principals_ops.create_principal),
        path="/api/auth/principals",
        method="POST",
        action="fenced",
        door=TEST_ROUTES_DOOR.name,
    )
    update_handler = register_operation_route(
        _SpecApp(),
        operation_metadata_of(principals_ops.update_principal),
        path="/api/auth/principals/{user_id}",
        method="PUT",
        action="fenced",
        door=TEST_ROUTES_DOOR.name,
    )

    list_resp = await list_handler(json_request("GET", "/api/auth/principals", body={}))
    assert list_resp.status_code == 200
    listed = response_data(list_resp)
    assert datetime.fromisoformat(listed[0]["created_at"]).tzinfo is not None

    create_resp = await create_handler(
        json_request("POST", "/api/auth/principals", body={"kind": "service", "display_name": "Svc", "role": "editor"})
    )
    assert create_resp.status_code == 200
    created = response_data(create_resp)
    assert datetime.fromisoformat(created["created_at"]).tzinfo is not None

    update_resp = await update_handler(
        json_request("PUT", "/api/auth/principals/seed", body={"display_name": "Renamed"}, user_id="seed")
    )
    assert update_resp.status_code == 200
    updated = response_data(update_resp)
    assert updated["display_name"] == "Renamed"
    assert datetime.fromisoformat(updated["created_at"]).tzinfo is not None


# -- PUT with a role ------------------------------------------------------------------


async def _editor_body() -> dict:
    return await roles.role_store().get_active_body("editor")


async def test_update_role_writes_the_role_s_scopes_condition_and_pointer_and_keeps_the_rest(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, admin_caller
) -> None:
    await _seed_roles(pg)
    pg.add_principal("h", kind="human", display_name="H")
    pg.add_policy("h", scopes=["read"], policy_data={"disabled": True})
    pg.principal("h")["disabled"] = True
    editor = await _editor_body()

    row = await principals_ops.update_principal(user_id="h", role="editor")

    body = pg.policy_body("h")
    assert body["scopes"] == editor["scopes"]
    assert body["condition"] == editor["condition"]
    assert body["policy_data"] == {"disabled": True, "role": "editor"}
    assert (row.display_name, row.disabled) == ("H", True)


async def test_update_role_and_display_name_in_one_call(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, admin_caller
) -> None:
    await _seed_roles(pg)
    pg.add_principal("s", kind="service", display_name="Old")
    pg.add_policy("s", scopes=["read"])

    row = await principals_ops.update_principal(user_id="s", display_name="New", role="viewer")

    assert row.display_name == "New"
    assert pg.policy_body("s")["policy_data"]["role"] == "viewer"


async def test_update_role_on_a_provider_claimed_principal_is_applied(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, admin_caller, login_provider: set[str]
) -> None:
    await _seed_roles(pg)
    pg.add_principal("h", kind="human", display_name="H")
    pg.add_policy("h", scopes=["read"])
    login_provider.add("h")

    await principals_ops.update_principal(user_id="h", role="viewer")

    assert pg.policy_body("h")["policy_data"]["role"] == "viewer"


async def test_update_role_with_disabled_on_a_provider_claimed_principal_is_the_provider_s_409_with_nothing_written(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, admin_caller, login_provider: set[str]
) -> None:
    await _seed_roles(pg)
    pg.add_principal("h", kind="human", display_name="H")
    pg.add_policy("h", scopes=["read"])
    login_provider.add("h")
    before = pg.policy_body("h")

    with pytest.raises(ConflictError, match="'accounts' accounts provider"):
        await principals_ops.update_principal(user_id="h", disabled=True, role="viewer")

    assert pg.policy_body("h") == before
    assert pg.principal("h")["disabled"] is False


async def test_update_unknown_role_is_400_with_nothing_written(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, admin_caller
) -> None:
    await _seed_roles(pg)
    pg.add_principal("s", kind="service", display_name="S")
    pg.add_policy("s", scopes=["read"])
    before = pg.policy_body("s")

    with pytest.raises(BadRequestError) as refused:
        await principals_ops.update_principal(user_id="s", role="nope", display_name="Renamed", disabled=True)

    assert str(refused.value) == "unknown role: 'nope'"
    assert pg.policy_body("s") == before
    assert (pg.principal("s")["display_name"], pg.principal("s")["disabled"]) == ("S", False)


async def test_demoting_the_last_enabled_admin_is_the_guard_s_409_with_nothing_written(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, admin_caller
) -> None:
    await _seed_roles(pg)
    pg.add_principal("a", kind="service", display_name="A")
    pg.add_policy("a", scopes=["*"])
    before = pg.policy_body("a")

    with pytest.raises(ConflictError) as refused:
        await principals_ops.update_principal(user_id="a", role="viewer", display_name="Renamed")

    assert str(refused.value) == _LAST_ADMIN_TEXT
    assert pg.policy_body("a") == before
    assert pg.principal("a")["display_name"] == "A"


async def test_the_admin_role_on_the_last_admin_meets_the_disable_s_refusal_having_changed_nothing(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, admin_caller
) -> None:
    await _seed_roles(pg)
    pg.add_principal("a", kind="service", display_name="A")
    pg.add_policy("a", scopes=["*"])
    before = pg.policy_body("a")

    with pytest.raises(ConflictError) as refused:
        await principals_ops.update_principal(user_id="a", role="admin", disabled=True)

    assert str(refused.value) == _LAST_ADMIN_TEXT
    assert pg.policy_body("a") == before
    assert pg.principal("a")["disabled"] is False


@pytest.mark.parametrize(
    ("fail", "owed"),
    [
        ("bump", "its enforcement is not yet refreshed"),
        ("history", "its policy's version history is not yet written"),
    ],
)
async def test_a_role_write_whose_completion_is_owed_is_503_with_the_role_standing(
    pg: FakeAccessControlPg,
    provider: SpyApiKeyProvider,
    redis: FakeRedis,
    admin_caller,
    monkeypatch,
    fail: str,
    owed: str,
) -> None:
    from types import SimpleNamespace

    from tai42_contract.errors import CompletionOwedError

    await _seed_roles(pg)
    pg.add_principal("s", kind="service", display_name="S")
    pg.add_policy("s", scopes=["read"])

    async def down(*_args: object) -> None:
        raise ConnectionError("store down")

    if fail == "bump":
        monkeypatch.setattr(policy_version, "bump_policy_version", down)
    else:
        monkeypatch.setattr(role_apply, "ac_policy_store", lambda: SimpleNamespace(write=down))

    with pytest.raises(CompletionOwedError) as owed_error:
        await principals_ops.update_principal(user_id="s", role="viewer", display_name="Renamed")

    assert str(owed_error.value) == f"principal s was given the role viewer; {owed}: store down"
    assert pg.policy_body("s")["policy_data"]["role"] == "viewer"
    assert pg.principal("s")["display_name"] == "Renamed"


async def test_the_update_and_delete_routes_answer_a_503_marked_as_owing_its_completion(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, admin_caller, monkeypatch
) -> None:
    await _seed_roles(pg)
    pg.add_principal("s", kind="service", display_name="S")
    pg.add_policy("s", scopes=["read"])

    async def down() -> None:
        raise ConnectionError("redis down")

    monkeypatch.setattr(policy_version, "bump_policy_version", down)
    update, delete = (
        register_operation_route(
            _SpecApp(),
            operation_metadata_of(op),
            path="/api/auth/principals/{user_id}",
            method=method,
            action="fenced",
            door=TEST_ROUTES_DOOR.name,
        )
        for op, method in ((principals_ops.update_principal, "PUT"), (principals_ops.delete_principal, "DELETE"))
    )

    updated = await update(json_request("PUT", "/api/auth/principals/s", body={"role": "viewer"}, user_id="s"))
    deleted = await delete(json_request("DELETE", "/api/auth/principals/s", body={}, user_id="s"))

    owed = "its enforcement is not yet refreshed: redis down"
    assert (updated.status_code, deleted.status_code) == (503, 503)
    assert response_json(updated) == {
        "error": f"principal s was given the role viewer; {owed}",
        "completion_owed": True,
    }
    assert response_json(deleted) == {"error": f"principal s was removed; {owed}", "completion_owed": True}
    assert pg.principal("s") is None


async def test_a_role_write_s_503_with_disabled_in_the_call_leaves_the_disabled_state_unwritten(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, admin_caller, monkeypatch
) -> None:
    from tai42_contract.errors import CompletionOwedError

    await _seed_roles(pg)
    pg.add_principal("s", kind="service", display_name="S")
    pg.add_policy("s", scopes=["read"])

    async def down() -> None:
        raise ConnectionError("redis down")

    monkeypatch.setattr(policy_version, "bump_policy_version", down)

    with pytest.raises(CompletionOwedError) as owed_error:
        await principals_ops.update_principal(user_id="s", role="viewer", disabled=True)

    assert str(owed_error.value) == (
        "principal s was given the role viewer, its disabled state left as it was; "
        "its enforcement is not yet refreshed: redis down"
    )
    assert pg.policy_body("s")["policy_data"]["role"] == "viewer"
    assert pg.principal("s")["disabled"] is False


async def test_a_principal_removed_between_the_two_reads_has_no_row(
    pg: FakeAccessControlPg, provider: SpyApiKeyProvider, redis: FakeRedis, admin_caller, monkeypatch
) -> None:
    pg.add_principal("kept", display_name="Kept")
    pg.add_principal("gone", display_name="Gone")
    read_roles = roles.principal_roles

    async def removed_before_the_role_read(user_ids: list[str]) -> dict[str, str | None]:
        return {user_id: role for user_id, role in (await read_roles(user_ids)).items() if user_id != "gone"}

    monkeypatch.setattr(roles, "principal_roles", removed_before_the_role_read)

    rows = await principals_ops.list_principals()

    assert [r.user_id for r in rows.root] == ["kept"]
