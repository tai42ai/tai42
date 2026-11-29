"""The ACTING-PRINCIPAL resolution the operations authority rules key on.

``resolve_caller`` names the identity the dispatch actually runs as: the bound execution
identity every door binds, never the request-scoped caller, so the ownership gate never keys
on one principal while the dispatch runs as another.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest
from tai42_contract.access_control import KEY_FINGERPRINT_CLAIM, OWNER_USER_ID_CLAIM
from tai42_contract.access_control.context import reset_request_user_id, set_request_user_id
from tai42_contract.access_control.models import AccessPolicy
from tai42_contract.template import TemplatedText

from tai42_skeleton.access_control import management
from tai42_skeleton.access_control.settings import AccessControlSettings
from tai42_skeleton.authz import execution as execution_module
from tai42_skeleton.authz.execution import RunsAsWriteError, bind_internal_identity
from tai42_skeleton.authz.execution_identity import reset_execution_identity, set_execution_identity
from tai42_skeleton.authz.identity import CallerIdentity
from tai42_skeleton.operations import _authority as authority
from tai42_skeleton.operations.errors import BadRequestError, NotFoundError, OperationFailedError

from .._fakes.access_control_gate import set_access_control
from .._fakes.ownership_check import set_ownership_gate


def _gate_on(monkeypatch: pytest.MonkeyPatch, *, policies: dict[str, AccessPolicy]) -> None:
    """Turn the gate ON with ``policies`` answering the enforcer's ``get_policy`` (an absent id
    resolves to the scope-less policy an unknown key has)."""
    set_access_control(monkeypatch, enable=True)

    class _Enforcer:
        def __init__(self, _settings) -> None:
            pass

        async def current_policy_version(self) -> int:
            return 0

        async def get_policy_at(self, user_id: str, version: int) -> AccessPolicy:
            return policies.get(user_id, AccessPolicy(scopes=[]))

        async def get_policy(self, user_id: str) -> AccessPolicy:
            return policies.get(user_id, AccessPolicy(scopes=[]))

    monkeypatch.setattr(authority, "policy_enforcer", _Enforcer)


@asynccontextmanager
async def _fire_as(runs_as: str) -> AsyncIterator[None]:
    """Run the body under ``runs_as`` as the bound execution identity, released in
    a ``finally`` so the binding cannot outlive the block."""
    token = set_execution_identity(CallerIdentity(user_id=runs_as, claims={}))
    try:
        yield
    finally:
        reset_execution_identity(token)


async def test_execution_identity_is_the_acting_principal(monkeypatch: pytest.MonkeyPatch) -> None:
    # A run acts as its bound identity even while an unrelated request-scope caller is still
    # bound — and that caller being an ADMIN must not leak its authority in.
    _gate_on(
        monkeypatch,
        policies={"root": AccessPolicy(scopes=["*"]), "k-exec": AccessPolicy(scopes=["hooks"])},
    )
    token = set_request_user_id("root")
    try:
        async with _fire_as("k-exec"):
            caller = await authority.resolve_caller()
    finally:
        reset_request_user_id(token)
    assert caller.caller_id == "k-exec"
    assert caller.is_admin is False
    assert caller.policy.scopes == ["hooks"]


async def test_execution_identity_admin_classification_reads_its_own_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    # An ownerless condition-free ``"*"`` key IS the admin discriminator, read
    # from the key's own stored policy — the same rule the request path applies.
    _gate_on(monkeypatch, policies={"k-root": AccessPolicy(scopes=["*"])})
    async with _fire_as("k-root"):
        caller = await authority.resolve_caller()
    assert caller.is_admin is True
    assert caller.owner_claim is None


async def test_execution_identity_owned_key_is_never_admin(monkeypatch: pytest.MonkeyPatch) -> None:
    # An owned key reads admin from its raw scopes, but its non-admin owner's condition
    # denies it the admin path on the fire path as on the request path.
    _gate_on(
        monkeypatch,
        policies={
            "k-exec": AccessPolicy(scopes=["*"], policy_data={OWNER_USER_ID_CLAIM: "alice"}),
            "alice": AccessPolicy(scopes=["*"], condition=TemplatedText(content="true")),
        },
    )
    async with _fire_as("k-exec"):
        caller = await authority.resolve_caller()
    assert caller.is_admin is False
    assert caller.owner_claim == "alice"


async def test_execution_identity_condition_bearing_key_is_never_admin(monkeypatch: pytest.MonkeyPatch) -> None:
    # A role-holder carries ``["*"]`` plus a jq condition; a scopes-only test would hand
    # every editor/viewer the admin path on a fire.
    _gate_on(
        monkeypatch,
        policies={"k-editor": AccessPolicy(scopes=["*"], condition=TemplatedText(content=".sub != null"))},
    )
    async with _fire_as("k-editor"):
        assert (await authority.resolve_caller()).is_admin is False


async def test_gate_off_is_the_deployment_principal_whatever_identity_is_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    # With access control OFF the one principal is the deployment's own, an administrator; no
    # policy store is read.
    monkeypatch.setattr(authority, "access_control_settings", lambda: AccessControlSettings(enable=False))
    set_ownership_gate(monkeypatch, enable=False)
    async with _fire_as("k-exec"):
        caller = await authority.resolve_caller()
    assert caller.caller_id == "deployment"
    assert caller.is_admin is True
    assert caller.policy.scopes == ["*"]


async def test_a_bound_internal_identity_resolves_as_the_platform_under_gate_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The platform acting for itself: no caller id, the universal scope, an administrator — the
    # policy store is never read for it.
    monkeypatch.setattr(authority, "access_control_settings", lambda: AccessControlSettings(enable=True))
    set_ownership_gate(monkeypatch, enable=True)

    def _no_store(_settings: object) -> object:
        raise AssertionError("the internal principal reads no policy")

    monkeypatch.setattr(authority, "policy_enforcer", _no_store)
    async with bind_internal_identity():
        caller = await authority.resolve_caller()
    assert caller == authority.Caller(
        caller_id=None, policy=AccessPolicy(scopes=["*"]), is_admin=True, owner_claim=None
    )


async def test_no_identity_bound_raises_a_typed_loud_failure_and_never_reads_the_request_caller(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # Gate ON with no identity bound: a LOUD typed 500, never a silent admin path, and a
    # request-scope caller is never a stand-in. The detail stays in the server log — the typed
    # error's text is echoed to the caller.
    _gate_on(monkeypatch, policies={"alice": AccessPolicy(scopes=["hooks"])})
    token = set_request_user_id("alice")
    try:
        with caplog.at_level("ERROR"), pytest.raises(OperationFailedError) as exc_info:
            await authority.resolve_caller()
    finally:
        reset_request_user_id(token)
    assert exc_info.value.status == 500
    assert str(exc_info.value.message) == "access_control: internal authority-resolution failure"
    assert "no acting identity is bound" in caplog.text


# -- the shared ownership predicate ------------------------------------------


async def test_require_owned_by_caller_unknown_key_is_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    # The api-key management surfaces owe their callers the 404/403 split, so an absent
    # key is distinguishable there — unlike at the runs_as bind door.
    async def _no_body(_user_id: str) -> dict | None:
        return None

    monkeypatch.setattr(management, "get_policy_body", _no_body)
    caller = authority.Caller(caller_id="alice", policy=AccessPolicy(scopes=[]), is_admin=False, owner_claim=None)
    with pytest.raises(NotFoundError, match="user not found"):
        await authority.require_owned_by_caller(caller, "ghost")


def test_owner_of_reads_the_one_ownership_home() -> None:
    # Absent, empty and ownerless policy_data all answer None, so no call site respells
    # the fallback.
    assert authority.owner_of({OWNER_USER_ID_CLAIM: "alice"}) == "alice"
    assert authority.owner_of({}) is None
    assert authority.owner_of(None) is None


# -- the runs_as bind check ---------------------------------------------

_ACCOUNT_LINE = (
    "runs_as key 'alice' is an account, not an api key; a route, hook, trigger link or schedule runs as an "
    "api key, so set runs_as to an api key instead"
)

# An account's policy row: it carries scopes but no per-mint fingerprint.
_ACCOUNT_POLICY = AccessPolicy(scopes=["read"])


def _caller(caller_id: str, *, admin: bool) -> authority.Caller:
    return authority.Caller(caller_id=caller_id, policy=AccessPolicy(scopes=["read"]), is_admin=admin, owner_claim=None)


def _principal_rows(monkeypatch: pytest.MonkeyPatch, rows: dict[str, dict]) -> None:
    async def _get_principal(user_id: str) -> dict | None:
        return rows.get(user_id)

    monkeypatch.setattr(management, "get_principal", _get_principal)


async def test_an_account_binding_its_own_identity_is_a_400(monkeypatch: pytest.MonkeyPatch) -> None:
    _gate_on(monkeypatch, policies={"alice": _ACCOUNT_POLICY})
    _principal_rows(monkeypatch, {"alice": {"user_id": "alice", "kind": "human"}})

    with pytest.raises(BadRequestError) as refused:
        await authority.assert_runs_as_bindable(_caller("alice", admin=False), "hook", "alice", owner="alice")
    assert str(refused.value) == _ACCOUNT_LINE


@pytest.mark.parametrize("admin", [False, True])
async def test_a_key_of_another_principal_or_none_is_the_one_400_whoever_writes(
    monkeypatch: pytest.MonkeyPatch, admin: bool
) -> None:
    owned_by_bob = AccessPolicy(scopes=["read"], policy_data={OWNER_USER_ID_CLAIM: "bob", KEY_FINGERPRINT_CLAIM: "fp"})
    _gate_on(monkeypatch, policies={"bob-bot": owned_by_bob, "alice": _ACCOUNT_POLICY})

    async def _never(_user_id: str) -> dict | None:
        raise AssertionError("the principal store is read only for a key of the owner")

    monkeypatch.setattr(management, "get_principal", _never)

    for runs_as in ("bob-bot", "alice", "nobody"):
        with pytest.raises(RunsAsWriteError, match=r"^runs_as names a key the owner does not hold$"):
            await authority.assert_runs_as_bindable(_caller("carol", admin=admin), "hook", runs_as, owner="carol")


async def test_a_row_without_a_fingerprint_and_no_principal_is_the_loud_500(monkeypatch: pytest.MonkeyPatch) -> None:
    _gate_on(monkeypatch, policies={"alice": _ACCOUNT_POLICY})
    _principal_rows(monkeypatch, {})

    with pytest.raises(OperationFailedError, match=r"^access_control: internal key-fingerprint resolution failure$"):
        await authority.assert_runs_as_bindable(_caller("alice", admin=False), "hook", "alice", owner="alice")


async def test_a_minted_key_binds_with_its_fingerprint(monkeypatch: pytest.MonkeyPatch) -> None:
    minted = AccessPolicy(scopes=["read"], policy_data={OWNER_USER_ID_CLAIM: "alice", KEY_FINGERPRINT_CLAIM: "fp-1"})
    _gate_on(monkeypatch, policies={"alice-bot": minted})
    _principal_rows(monkeypatch, {})
    standing = object()

    async def _carries(_enforcer, runs_as: str, *, bound_fingerprint: str) -> object:
        assert (runs_as, bound_fingerprint) == ("alice-bot", "fp-1")
        return standing

    async def _evaluable(resolved: object) -> None:
        assert resolved is standing

    monkeypatch.setattr(authority, "assert_key_carries_authority", _carries)
    monkeypatch.setattr(authority, "assert_runs_as_evaluable", _evaluable)

    assert (
        await authority.assert_runs_as_bindable(_caller("alice-bot", admin=False), "hook", "alice-bot", owner="alice")
        == "fp-1"
    )


@pytest.mark.parametrize("runs_as", [None, ""])
async def test_the_write_rule_requires_a_key_with_access_control_on(
    monkeypatch: pytest.MonkeyPatch, runs_as: str | None
) -> None:
    _gate_on(monkeypatch, policies={})

    with pytest.raises(RunsAsWriteError) as refused:
        await authority.assert_runs_as_bindable(_caller("root", admin=True), "trigger link", runs_as, owner="root")
    assert str(refused.value) == "a trigger link needs a key to run as: set runs_as"
    assert isinstance(refused.value, BadRequestError)


async def test_the_write_rule_refuses_a_key_with_access_control_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(execution_module, "access_control_settings", lambda: AccessControlSettings(enable=False))
    set_ownership_gate(monkeypatch, enable=False)

    with pytest.raises(RunsAsWriteError) as refused:
        await authority.assert_runs_as_bindable(
            _caller("deployment", admin=True), "hook", "alice-bot", owner="deployment"
        )
    assert str(refused.value) == "runs_as names a key the owner does not hold"


async def test_a_keyless_write_with_access_control_off_stores_no_fingerprint(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(execution_module, "access_control_settings", lambda: AccessControlSettings(enable=False))
    set_ownership_gate(monkeypatch, enable=False)

    def _never(_settings: object) -> None:
        raise AssertionError("no key is read with access control off")

    monkeypatch.setattr(authority, "policy_enforcer", _never)

    assert (
        await authority.assert_runs_as_bindable(_caller("deployment", admin=True), "schedule", None, owner="deployment")
        is None
    )
