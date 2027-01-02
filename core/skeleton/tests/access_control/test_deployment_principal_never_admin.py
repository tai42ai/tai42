"""The deployment's own principal is never an admin, at every door that writes a principal's policy.

The one refusal (``DeploymentPrincipalAdminError``, nothing written) sits at the guard every
principal policy write passes: a role assignment, a key/policy-door edit, a scope edit and a
rollback. A write that leaves its policy short of admin passes; another principal is made an
admin as before. The HTTP doors answer the refusal 409.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.access_control.models import AccessPolicy
from tai42_contract.template import TemplatedText

from tai42_skeleton.access_control import api_key_lifecycle, management, principal_lifecycle
from tai42_skeleton.access_control.deployment import DEPLOYMENT_PRINCIPAL
from tai42_skeleton.access_control.policy_rows import ROLE_POINTER_KEY
from tai42_skeleton.access_control.role_apply import apply_role
from tai42_skeleton.access_control.role_surface import seed_default_roles
from tai42_skeleton.access_control.roles import EDITOR_ROLE, RESERVED_ADMIN_ROLE
from tai42_skeleton.access_control.settings import AccessControlSettings
from tai42_skeleton.access_control.user import DeploymentPrincipalAdminError
from tai42_skeleton.operations import principals as principals_ops
from tai42_skeleton.operations._authority import Caller
from tai42_skeleton.operations.api_keys import keys, policy_history
from tai42_skeleton.operations.errors import ConflictError
from tai42_skeleton.versioning import store as versioning_module

from .._fakes.memory_versioned_store import MemoryVersionedStore
from .._fakes.resolved_caller import resolve_caller_as_admin
from .conftest import FakeAccessControlPg

pytestmark = pytest.mark.usefixtures("provider", "redis", "process_app_bound")

_REFUSAL = "principal 'deployment' is the deployment's own and is never made an admin"
_ADMIN_BODY = {"scopes": ["*"], "policy_data": {}, "condition": None}


@pytest.fixture(autouse=True)
def _wire(monkeypatch: pytest.MonkeyPatch) -> None:
    store = MemoryVersionedStore()
    monkeypatch.setattr(versioning_module, "versioned_store", lambda: store)
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", "secret")


@pytest.fixture
async def deployment(pg: FakeAccessControlPg) -> dict[str, Any]:
    await seed_default_roles()
    await principal_lifecycle.seed_deployment_principal(EDITOR_ROLE)
    return pg.policy_body(DEPLOYMENT_PRINCIPAL)


@pytest.fixture
def admin_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    caller = Caller(caller_id="root", policy=AccessPolicy(scopes=["*"]), is_admin=True, owner_claim=None)

    async def _resolve() -> Caller:
        return caller

    for doors in (keys, policy_history):
        monkeypatch.setattr(doors, "resolve_caller", _resolve)
        monkeypatch.setattr(doors, "access_control_settings", lambda: AccessControlSettings(enable=True))


# -- the guard's one refusal, at every write -----------------------------------------


async def test_the_admin_role_is_refused(pg: FakeAccessControlPg, deployment: dict[str, Any]) -> None:
    with pytest.raises(DeploymentPrincipalAdminError, match=_REFUSAL):
        await apply_role(DEPLOYMENT_PRINCIPAL, RESERVED_ADMIN_ROLE)
    assert pg.policy_body(DEPLOYMENT_PRINCIPAL) == deployment


async def test_an_accounts_provider_s_admin_role_is_refused(
    pg: FakeAccessControlPg, deployment: dict[str, Any]
) -> None:
    with pytest.raises(DeploymentPrincipalAdminError, match=_REFUSAL):
        await principal_lifecycle.SkeletonAccountsAdminServices().apply_role(DEPLOYMENT_PRINCIPAL, RESERVED_ADMIN_ROLE)
    assert pg.policy_body(DEPLOYMENT_PRINCIPAL) == deployment


async def test_a_policy_edit_to_the_admin_shape_is_refused(pg: FakeAccessControlPg, deployment: dict[str, Any]) -> None:
    with pytest.raises(DeploymentPrincipalAdminError, match=_REFUSAL):
        await api_key_lifecycle.edit_user_payload(DEPLOYMENT_PRINCIPAL, condition=None)
    assert pg.policy_body(DEPLOYMENT_PRINCIPAL) == deployment


async def test_a_rollback_to_an_admin_body_is_refused(pg: FakeAccessControlPg, deployment: dict[str, Any]) -> None:
    with pytest.raises(DeploymentPrincipalAdminError, match=_REFUSAL):
        await management.restore_policy_body(DEPLOYMENT_PRINCIPAL, dict(_ADMIN_BODY))
    assert pg.policy_body(DEPLOYMENT_PRINCIPAL) == deployment


async def test_a_role_short_of_admin_is_applied(pg: FakeAccessControlPg, deployment: dict[str, Any]) -> None:
    await apply_role(DEPLOYMENT_PRINCIPAL, "viewer")
    assert pg.policy_body(DEPLOYMENT_PRINCIPAL)["policy_data"][ROLE_POINTER_KEY] == "viewer"


async def test_a_policy_edit_short_of_admin_is_written(pg: FakeAccessControlPg, deployment: dict[str, Any]) -> None:
    committed = await api_key_lifecycle.edit_user_payload(DEPLOYMENT_PRINCIPAL, condition=TemplatedText(content="true"))
    assert committed is not None
    assert pg.policy_body(DEPLOYMENT_PRINCIPAL)["condition"] == {"content": "true"}


async def test_another_principal_is_made_an_admin(pg: FakeAccessControlPg, deployment: dict[str, Any]) -> None:
    pg.add_principal("alice", kind="human", display_name="alice")
    await apply_role("alice", RESERVED_ADMIN_ROLE)
    assert pg.policy_body("alice")["scopes"] == ["*"]
    assert pg.policy_body("alice")["condition"] is None


# -- the HTTP doors answer it 409 -----------------------------------------------------


async def test_the_edit_door_answers_409(
    pg: FakeAccessControlPg, deployment: dict[str, Any], admin_caller: None
) -> None:
    with pytest.raises(ConflictError, match=_REFUSAL):
        await keys.edit_api_key(DEPLOYMENT_PRINCIPAL, {"condition": None})
    assert pg.policy_body(DEPLOYMENT_PRINCIPAL) == deployment


async def test_the_scope_edit_door_answers_409(
    pg: FakeAccessControlPg, deployment: dict[str, Any], admin_caller: None
) -> None:
    # A condition-free policy short of admin: only the universal scope would make it one.
    pg.add_route("/x", "things")
    await keys.edit_api_key(DEPLOYMENT_PRINCIPAL, {"scopes": ["things"], "condition": None})
    edited = pg.policy_body(DEPLOYMENT_PRINCIPAL)
    assert edited["scopes"] == ["things"]
    assert edited["condition"] is None
    with pytest.raises(ConflictError, match=_REFUSAL):
        await keys.modify_api_key_scopes(DEPLOYMENT_PRINCIPAL, add=["*"], remove=[])
    assert pg.policy_body(DEPLOYMENT_PRINCIPAL) == edited


async def test_the_rollback_door_answers_409(
    pg: FakeAccessControlPg, deployment: dict[str, Any], admin_caller: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _History:
        async def get_version(self, _user_id: str, _version: int) -> SimpleNamespace:
            return SimpleNamespace(body=dict(_ADMIN_BODY))

        async def rollback(self, _user_id: str, _version: int) -> None:  # pragma: no cover - refused first
            raise AssertionError("the history pointer must not move on a refusal")

    monkeypatch.setattr(policy_history, "ac_policy_store", lambda: _History())
    with pytest.raises(ConflictError, match=_REFUSAL):
        await policy_history.rollback_policy(DEPLOYMENT_PRINCIPAL, 1)
    assert pg.policy_body(DEPLOYMENT_PRINCIPAL) == deployment


async def test_the_principal_update_door_answers_409_with_nothing_written(
    pg: FakeAccessControlPg, deployment: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    resolve_caller_as_admin(monkeypatch, principals_ops)
    with pytest.raises(ConflictError) as refused:
        await principals_ops.update_principal(DEPLOYMENT_PRINCIPAL, role=RESERVED_ADMIN_ROLE, display_name="Renamed")
    assert str(refused.value) == _REFUSAL
    assert pg.policy_body(DEPLOYMENT_PRINCIPAL) == deployment
    assert pg.principal(DEPLOYMENT_PRINCIPAL)["display_name"] != "Renamed"
