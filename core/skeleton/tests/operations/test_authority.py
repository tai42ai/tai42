"""The ACTING-PRINCIPAL resolution the operations authority rules key on.

``resolve_caller`` names the identity the dispatch actually runs as: the bound execution
identity every door binds, never the request-scoped caller, so the ownership gate never keys
on one principal while the dispatch runs as another.
"""

from __future__ import annotations

import pytest
from tai42_contract.access_control import KEY_FINGERPRINT_CLAIM, OWNER_USER_ID_CLAIM
from tai42_contract.access_control.context import reset_request_user_id, set_request_user_id
from tai42_contract.access_control.models import AccessPolicy
from tai42_contract.template import TemplatedText

from tai42_skeleton.access_control import management
from tai42_skeleton.authz.execution import RunsAsWriteError, bind_internal_identity
from tai42_skeleton.authz.identity import CallerIdentity
from tai42_skeleton.authz.refusals import IdentityAuthorityError
from tai42_skeleton.operations import _authority as authority
from tai42_skeleton.operations.errors import BadRequestError, NotFoundError, OperationFailedError

from .._fakes.access_control_gate import set_access_control, set_caller_resolution_gate, set_execution_gate
from .._fakes.caller_identity import executing_as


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


async def test_execution_identity_is_the_acting_principal(monkeypatch: pytest.MonkeyPatch) -> None:
    # A run acts as its bound identity even while an unrelated request-scope caller is still
    # bound — and that caller being an ADMIN must not leak its authority in.
    _gate_on(
        monkeypatch,
        policies={"root": AccessPolicy(scopes=["*"]), "k-exec": AccessPolicy(scopes=["hooks"])},
    )
    token = set_request_user_id("root")
    try:
        with executing_as(CallerIdentity(user_id="k-exec", claims={})):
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
    with executing_as(CallerIdentity(user_id="k-root", claims={})):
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
    with executing_as(CallerIdentity(user_id="k-exec", claims={})):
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
    with executing_as(CallerIdentity(user_id="k-editor", claims={})):
        assert (await authority.resolve_caller()).is_admin is False


async def test_gate_off_is_the_deployment_principal_whatever_identity_is_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    # With access control OFF the one principal is the deployment's own, an administrator; no
    # policy store is read.
    set_caller_resolution_gate(monkeypatch, enable=False)
    with executing_as(CallerIdentity(user_id="k-exec", claims={})):
        caller = await authority.resolve_caller()
    assert caller.caller_id == "deployment"
    assert caller.is_admin is True
    assert caller.policy.scopes == ["*"]


async def test_a_bound_internal_identity_resolves_as_the_platform_under_gate_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The platform acting for itself: no caller id, the universal scope, an administrator — the
    # policy store is never read for it.
    set_caller_resolution_gate(monkeypatch, enable=True)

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
    assert refused.value.extra == {"field": "runs_as"}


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
        with pytest.raises(RunsAsWriteError, match=r"^runs_as names a key the owner does not hold$") as refused:
            await authority.assert_runs_as_bindable(_caller("carol", admin=admin), "hook", runs_as, owner="carol")
        assert refused.value.extra == {"field": "runs_as"}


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

    async def _carries(_enforcer, runs_as: str, *, bound_fingerprint: str, version: int) -> object:
        assert (runs_as, bound_fingerprint) == ("alice-bot", "fp-1")
        return standing

    async def _evaluable(resolved: object) -> None:
        assert resolved is standing

    monkeypatch.setattr(authority, "assert_identity_carries_authority", _carries)
    monkeypatch.setattr(authority, "assert_runs_as_evaluable", _evaluable)

    assert (
        await authority.assert_runs_as_bindable(_caller("alice-bot", admin=False), "hook", "alice-bot", owner="alice")
        == "fp-1"
    )


async def test_the_write_reads_the_key_s_holder_and_its_standing_at_one_policy_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    minted = AccessPolicy(scopes=["read"], policy_data={OWNER_USER_ID_CLAIM: "alice", KEY_FINGERPRINT_CLAIM: "fp-1"})
    set_access_control(monkeypatch, enable=True)
    _principal_rows(monkeypatch, {})
    versions = iter(range(7, 100))
    holder_reads: list[int] = []

    class _EditedBetweenReads:
        """Each version read answers a newer version, as a store edited between two reads does."""

        def __init__(self, _settings) -> None:
            pass

        async def current_policy_version(self) -> int:
            return next(versions)

        async def get_policy_at(self, user_id: str, version: int) -> AccessPolicy:
            holder_reads.append(version)
            return minted

        async def get_policy(self, user_id: str) -> AccessPolicy:
            holder_reads.append(-1)
            return minted

    standing_reads: list[int] = []

    async def _carries(_enforcer, runs_as: str, *, bound_fingerprint: str, version: int) -> object:
        standing_reads.append(version)
        return object()

    async def _evaluable(_resolved: object) -> None:
        return None

    monkeypatch.setattr(authority, "policy_enforcer", _EditedBetweenReads)
    monkeypatch.setattr(authority, "assert_identity_carries_authority", _carries)
    monkeypatch.setattr(authority, "assert_runs_as_evaluable", _evaluable)

    await authority.assert_runs_as_bindable(_caller("alice", admin=False), "hook", "alice-bot", owner="alice")
    assert (holder_reads, standing_reads) == ([7], [7])


async def test_a_key_that_cannot_carry_a_fire_is_refused_on_the_runs_as_member(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    minted = AccessPolicy(scopes=["read"], policy_data={OWNER_USER_ID_CLAIM: "alice", KEY_FINGERPRINT_CLAIM: "fp-1"})
    _gate_on(monkeypatch, policies={"alice-bot": minted})
    _principal_rows(monkeypatch, {})

    async def _disabled(_enforcer, runs_as: str, *, bound_fingerprint: str, version: int) -> object:
        raise IdentityAuthorityError(
            f"key {runs_as!r} is disabled", principal=runs_as, defect="is disabled", noun="key"
        )

    monkeypatch.setattr(authority, "assert_identity_carries_authority", _disabled)

    with pytest.raises(RunsAsWriteError) as refused:
        await authority.assert_runs_as_bindable(_caller("alice", admin=False), "hook", "alice-bot", owner="alice")
    assert str(refused.value) == (
        "runs_as key 'alice-bot' is disabled, so no background execution can run under 'alice-bot'"
    )
    assert refused.value.extra == {"field": "runs_as"}


@pytest.mark.parametrize("runs_as", [None, ""])
async def test_the_write_rule_requires_a_key_with_access_control_on(
    monkeypatch: pytest.MonkeyPatch, runs_as: str | None
) -> None:
    _gate_on(monkeypatch, policies={})

    with pytest.raises(RunsAsWriteError) as refused:
        await authority.assert_runs_as_bindable(_caller("root", admin=True), "trigger link", runs_as, owner="root")
    assert str(refused.value) == "a trigger link needs a key to run as: set runs_as"
    assert refused.value.extra == {"field": "runs_as"}
    assert isinstance(refused.value, BadRequestError)


async def test_the_write_rule_refuses_a_key_with_access_control_off(monkeypatch: pytest.MonkeyPatch) -> None:
    set_execution_gate(monkeypatch, enable=False)

    with pytest.raises(RunsAsWriteError) as refused:
        await authority.assert_runs_as_bindable(
            _caller("deployment", admin=True), "hook", "alice-bot", owner="deployment"
        )
    assert str(refused.value) == "runs_as names a key the owner does not hold"
    assert refused.value.extra == {"field": "runs_as"}


async def test_a_keyless_write_with_access_control_off_stores_no_fingerprint(monkeypatch: pytest.MonkeyPatch) -> None:
    set_execution_gate(monkeypatch, enable=False)

    def _never(_settings: object) -> None:
        raise AssertionError("no key is read with access control off")

    monkeypatch.setattr(authority, "policy_enforcer", _never)

    assert (
        await authority.assert_runs_as_bindable(_caller("deployment", admin=True), "schedule", None, owner="deployment")
        is None
    )
