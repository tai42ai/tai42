"""The synthetic identity a background fire runs AS, and the contextvar it is bound into.

Everything the identity carries is read live from the policy store at the moment of the
fire — never from a token — so disabling or deleting the key or its owner is refused by the
next build. The binding lives in a contextvar distinct from the three request-scope identity
vars, so a background execution is never mistaken for an authenticated caller.
"""

from __future__ import annotations

import asyncio

import pytest
from tai42_contract.access_control import KEY_FINGERPRINT_CLAIM, OWNER_USER_ID_CLAIM
from tai42_contract.access_control.context import (
    acting_identity,
    acting_principal,
    caller_may_read_secrets,
    get_current_user_id,
    reset_request_secret_capability,
    set_request_secret_capability,
)

from tai42_skeleton.access_control.request_scopes import get_request_effective_scopes, get_request_identity_claims
from tai42_skeleton.authz.execution import (
    bind_execution_identity,
    bind_internal_identity,
    build_execution_identity,
    execution_identity_scope,
    rebuild_door_identity,
    rebuild_execution_identity,
)
from tai42_skeleton.authz.execution_identity import get_execution_identity
from tai42_skeleton.authz.identity import (
    DEPLOYMENT_IDENTITY,
    INTERNAL_PRINCIPAL,
    CallerIdentity,
    resolve_caller_identity,
)
from tai42_skeleton.authz.refusals import IdentityBindError
from tai42_skeleton.operations.errors import PermissionDeniedError

from .._fakes.access_control_gate import set_execution_gate

pytestmark = pytest.mark.usefixtures("execution_gate_on")


# -- what the identity carries ------------------------------------------------


def test_an_unowned_key_carries_no_owner_claim(ac_env, bound_app) -> None:
    # The owner claim is OMITTED, never ``None``, so the owner second-pass is skipped.
    ac_env.add_policy("k-fire", scopes=["hooks", "tools"], policy_data={KEY_FINGERPRINT_CLAIM: "fp-k-fire"})

    identity = asyncio.run(build_execution_identity("k-fire", bound_fingerprint="fp-k-fire"))

    assert identity.user_id == "k-fire"
    # An ownerless key acts as itself.
    assert identity.principal == "k-fire"
    assert identity.claims == {}
    assert OWNER_USER_ID_CLAIM not in (identity.claims or {})
    # A fire is never the platform-internal principal.
    assert identity.is_internal is False


def test_an_owned_key_carries_its_owner_and_no_decided_scope_set(ac_env, bound_app) -> None:
    # NO scope set rides with the identity: the owner attenuation is re-derived from both
    # live policies at every dispatch, so a snapshot here would be stale on a mid-fire de-scope.
    ac_env.add_policy(
        "k-fire",
        scopes=["hooks", "tools"],
        policy_data={OWNER_USER_ID_CLAIM: "alice", KEY_FINGERPRINT_CLAIM: "fp-k-fire"},
    )
    ac_env.add_policy("alice", scopes=["hooks"])

    identity = asyncio.run(build_execution_identity("k-fire", bound_fingerprint="fp-k-fire"))

    # The key that acted, beside the account it acts as.
    assert (identity.user_id, identity.principal) == ("k-fire", "alice")
    assert identity.claims == {OWNER_USER_ID_CLAIM: "alice"}
    assert identity.effective_scopes is None


def test_the_owner_is_read_from_the_stored_policy_not_from_a_token(ac_env, bound_app) -> None:
    # A fire presents no token, so the owner reference can only come from stored policy_data.
    ac_env.add_policy(
        "k-fire",
        scopes=["hooks"],
        policy_data={OWNER_USER_ID_CLAIM: "alice", "tier": "gold", KEY_FINGERPRINT_CLAIM: "fp-k-fire"},
    )
    ac_env.add_policy("alice", scopes=["hooks"])

    identity = asyncio.run(build_execution_identity("k-fire", bound_fingerprint="fp-k-fire"))

    # ONLY the owner reference is carried; no other stored field becomes an identity claim.
    assert identity.claims == {OWNER_USER_ID_CLAIM: "alice"}


def test_access_control_disabled_builds_the_deployment_identity_whatever_key_is_given(
    monkeypatch: pytest.MonkeyPatch,
) -> None:

    set_execution_gate(monkeypatch, enable=False)
    identity = asyncio.run(build_execution_identity("k-fire", bound_fingerprint="fp-k-fire"))
    # No policy store to read: the one principal there is — the deployment's own account, an
    # administrator with no key behind it.
    assert identity == CallerIdentity(
        user_id="deployment", principal="deployment", is_admin=True, principal_is_admin=True, key_fingerprint=""
    )
    assert asyncio.run(rebuild_execution_identity("k-fire")) == identity


# -- the key that cannot carry authority at all -------------------------------


def test_an_unknown_key_is_refused(ac_env, bound_app) -> None:
    # Refusing here, rather than returning an authority-less identity, is what stops a
    # capability-tool fire (never scope-checked) under a key that no longer exists.
    with pytest.raises(PermissionDeniedError, match="has no policy"):
        asyncio.run(build_execution_identity("ghost", bound_fingerprint="fp-ghost"))


def test_a_disabled_key_is_refused(ac_env, bound_app) -> None:
    ac_env.add_policy("k-fire", scopes=["hooks"], policy_data={"disabled": True, KEY_FINGERPRINT_CLAIM: "fp-k-fire"})
    with pytest.raises(PermissionDeniedError, match="is disabled"):
        asyncio.run(build_execution_identity("k-fire", bound_fingerprint="fp-k-fire"))


def test_a_key_whose_owner_is_disabled_is_refused(ac_env, bound_app) -> None:
    ac_env.add_policy(
        "k-fire", scopes=["hooks"], policy_data={OWNER_USER_ID_CLAIM: "alice", KEY_FINGERPRINT_CLAIM: "fp-k-fire"}
    )
    ac_env.add_policy("alice", scopes=["hooks"], policy_data={"disabled": True})
    with pytest.raises(PermissionDeniedError, match="owner 'alice' of key 'k-fire' is disabled"):
        asyncio.run(build_execution_identity("k-fire", bound_fingerprint="fp-k-fire"))


def test_a_key_whose_owner_has_no_policy_is_refused(ac_env, bound_app) -> None:
    ac_env.add_policy(
        "k-fire", scopes=["hooks"], policy_data={OWNER_USER_ID_CLAIM: "alice", KEY_FINGERPRINT_CLAIM: "fp-k-fire"}
    )
    with pytest.raises(PermissionDeniedError, match="owner 'alice' of key 'k-fire' has no policy"):
        asyncio.run(build_execution_identity("k-fire", bound_fingerprint="fp-k-fire"))


# -- every authority reduction lands on the NEXT build ------------------------


def test_deleting_the_key_denies_the_next_fire(ac_env, bound_app) -> None:
    ac_env.add_policy("k-fire", scopes=["hooks"], policy_data={KEY_FINGERPRINT_CLAIM: "fp-k-fire"})
    assert asyncio.run(build_execution_identity("k-fire", bound_fingerprint="fp-k-fire")).user_id == "k-fire"

    ac_env.policies = [p for p in ac_env.policies if p["user_id"] != "k-fire"]

    with pytest.raises(PermissionDeniedError, match="has no policy"):
        asyncio.run(build_execution_identity("k-fire", bound_fingerprint="fp-k-fire"))


# -- the immutable per-mint fingerprint: a revoke+remint of the same user_id ---


def test_a_revoke_remint_of_the_same_user_id_denies_the_old_binding(ac_env, bound_app) -> None:
    # A remint of the same user_id writes a fresh fingerprint (here admin-shaped), so the
    # record's bound F1 no longer matches and the fire is denied fail-closed.
    ac_env.add_policy("svc", scopes=["hooks"], policy_data={KEY_FINGERPRINT_CLAIM: "F1"})
    assert asyncio.run(build_execution_identity("svc", bound_fingerprint="F1")).user_id == "svc"

    # Revoke + remint the same user_id: a brand-new fingerprint, admin-shaped.
    ac_env.policies = [p for p in ac_env.policies if p["user_id"] != "svc"]
    ac_env.add_policy("svc", scopes=["*"], policy_data={KEY_FINGERPRINT_CLAIM: "F2"})

    with pytest.raises(PermissionDeniedError, match="key 'svc' no longer matches the bound identity"):
        asyncio.run(build_execution_identity("svc", bound_fingerprint="F1"))


def test_a_live_key_carrying_the_bound_fingerprint_still_fires(ac_env, bound_app) -> None:
    # Non-vacuity: the deny above is the mismatch, not the check refusing every key.
    ac_env.add_policy("svc", scopes=["hooks"], policy_data={KEY_FINGERPRINT_CLAIM: "F1"})
    assert asyncio.run(build_execution_identity("svc", bound_fingerprint="F1")).user_id == "svc"


def test_a_live_key_with_no_fingerprint_is_refused(ac_env, bound_app) -> None:
    # Absent is not a wildcard: no stored fingerprint fails the same equality.
    ac_env.add_policy("svc", scopes=["hooks"])
    with pytest.raises(PermissionDeniedError, match="key 'svc' no longer matches the bound identity"):
        asyncio.run(build_execution_identity("svc", bound_fingerprint="F1"))


# -- the binding: set + finally-reset, per task --------------------------------


def test_bind_sets_for_the_body_and_releases_afterwards(ac_env, bound_app) -> None:
    ac_env.add_policy("k-fire", scopes=["hooks"], policy_data={KEY_FINGERPRINT_CLAIM: "fp-k-fire"})

    async def run() -> None:
        assert get_execution_identity() is None
        async with bind_execution_identity(
            "k-fire", bound_fingerprint="fp-k-fire", door="schedule", owner=None
        ) as identity:
            assert get_execution_identity() is identity
            assert identity.user_id == "k-fire"
        assert get_execution_identity() is None

    asyncio.run(run())


def test_bind_releases_even_when_the_body_raises(ac_env, bound_app) -> None:
    ac_env.add_policy("k-fire", scopes=["hooks"], policy_data={KEY_FINGERPRINT_CLAIM: "fp-k-fire"})

    async def run() -> None:
        with pytest.raises(RuntimeError, match="boom"):
            async with bind_execution_identity("k-fire", bound_fingerprint="fp-k-fire", door="schedule", owner=None):
                raise RuntimeError("boom")
        # The binding cannot outlive the dispatch it was opened for.
        assert get_execution_identity() is None

    asyncio.run(run())


def test_a_refused_key_never_enters_the_body_and_binds_nothing(ac_env, bound_app) -> None:
    async def run() -> None:
        entered = False
        with pytest.raises(IdentityBindError) as refused:
            async with bind_execution_identity("ghost", bound_fingerprint="fp-ghost", door="schedule", owner=None):
                entered = True  # pragma: no cover - the body must not run
        assert str(refused.value) == "the schedule door's identity cannot be bound: its key has no policy"
        assert entered is False
        assert get_execution_identity() is None

    asyncio.run(run())


def test_concurrent_tasks_each_carry_their_own_key(ac_env, bound_app) -> None:
    # A contextvar set inside a task is invisible to siblings and to the gathering parent,
    # which is what lets a fanned-out event fire each hook under its own key.
    for key in ("k-a", "k-b", "k-c"):
        ac_env.add_policy(key, scopes=["hooks"], policy_data={KEY_FINGERPRINT_CLAIM: f"fp-{key}"})

    async def run() -> list[str]:
        async def fire(key: str) -> str:
            async with bind_execution_identity(key, bound_fingerprint=f"fp-{key}", door="schedule", owner=None):
                await asyncio.sleep(0)  # yield so the tasks interleave
                bound = get_execution_identity()
                assert bound is not None
                return bound.user_id or ""

        seen = await asyncio.gather(fire("k-a"), fire("k-b"), fire("k-c"))
        # Nothing leaked out of the fan-out.
        assert get_execution_identity() is None
        return list(seen)

    assert asyncio.run(run()) == ["k-a", "k-b", "k-c"]


def test_an_inner_binding_shadows_an_outer_one_for_its_task_only(ac_env, bound_app) -> None:
    # A trigger link binds its key around the fan-out while each hook re-binds its own.
    ac_env.add_policy("k-link", scopes=["hooks"], policy_data={KEY_FINGERPRINT_CLAIM: "fp-k-link"})
    ac_env.add_policy("k-hook", scopes=["hooks"], policy_data={KEY_FINGERPRINT_CLAIM: "fp-k-hook"})

    async def run() -> None:
        async with bind_execution_identity("k-link", bound_fingerprint="fp-k-link", door="schedule", owner=None):

            async def inner() -> str:
                async with bind_execution_identity(
                    "k-hook", bound_fingerprint="fp-k-hook", door="schedule", owner=None
                ):
                    bound = get_execution_identity()
                    assert bound is not None
                    return bound.user_id or ""

            assert await asyncio.gather(inner()) == ["k-hook"]
            outer = get_execution_identity()
            assert outer is not None
            assert outer.user_id == "k-link"

    asyncio.run(run())


# -- the acting value a plugin reads: one per set of rights --------------------

_ALICE = CallerIdentity(user_id="alice", principal="alice", key_fingerprint="")


def _acting_value(identity: CallerIdentity | None) -> str | None:
    with execution_identity_scope(identity):
        return acting_identity()


def test_each_set_of_rights_has_its_own_acting_value() -> None:
    identities = [
        _ALICE,
        CallerIdentity(user_id="bob", principal="bob", key_fingerprint=""),
        CallerIdentity(user_id="alice-key", principal="alice", key_fingerprint="fp"),
        # The same key once its owner is an administrator: it is restricted to its own records no more.
        CallerIdentity(user_id="alice-key", principal="alice", principal_is_admin=True, key_fingerprint="fp"),
        CallerIdentity(user_id="alice", principal="alice", is_admin=True, key_fingerprint=""),
        DEPLOYMENT_IDENTITY,
        INTERNAL_PRINCIPAL,
        # No name and an empty one, and names holding what could separate two of them.
        CallerIdentity(),
        CallerIdentity(user_id=""),
        CallerIdentity(principal=""),
        CallerIdentity(user_id='a", "b', principal="c"),
        CallerIdentity(user_id="a", principal='b", "c'),
    ]
    values = [_acting_value(identity) for identity in identities]

    assert None not in values
    assert len(set(values)) == len(identities)


def test_the_acting_value_is_the_same_for_the_same_rights_however_the_run_began() -> None:
    request = CallerIdentity(
        user_id="alice", principal="alice", claims={"email": "a@site.example"}, key_fingerprint="", is_request=True
    )

    assert _acting_value(request) == _acting_value(_ALICE) is not None
    # The acting value does not tell two mints of one key apart.
    first, again = (CallerIdentity(user_id="k", principal="alice", key_fingerprint=mint) for mint in ("fp-1", "fp-2"))
    assert _acting_value(first) == _acting_value(again)


def test_a_nested_scope_restores_the_outer_acting_value() -> None:
    assert acting_identity() is None
    with execution_identity_scope(_ALICE):
        outer = acting_identity()
        with execution_identity_scope(None):
            assert acting_identity() is None
            assert get_execution_identity() is None
            assert caller_may_read_secrets() is False
        assert acting_identity() == outer is not None
        with execution_identity_scope(INTERNAL_PRINCIPAL):
            assert acting_identity() != outer
        with pytest.raises(RuntimeError, match="boom"), execution_identity_scope(INTERNAL_PRINCIPAL):
            raise RuntimeError("boom")
        assert acting_identity() == outer
    assert acting_identity() is None


# -- the acting principal a plugin reads: the account the run acts as -----------


@pytest.mark.parametrize(
    ("identity", "expected"),
    [
        pytest.param(CallerIdentity(user_id="k", principal="alice", key_fingerprint="fp"), "alice", id="owned-key"),
        pytest.param(_ALICE, "alice", id="account"),
        pytest.param(DEPLOYMENT_IDENTITY, "deployment", id="deployment"),
        pytest.param(INTERNAL_PRINCIPAL, None, id="platform-for-itself"),
        pytest.param(None, None, id="none-bound"),
    ],
)
def test_the_scope_binds_the_account_the_identity_acts_as(
    identity: CallerIdentity | None, expected: str | None
) -> None:
    with execution_identity_scope(identity):
        assert acting_principal() == expected
    assert acting_principal() is None


def test_a_built_owned_key_s_run_acts_as_its_owner(ac_env, bound_app) -> None:
    ac_env.add_policy(
        "k-fire", scopes=["hooks"], policy_data={OWNER_USER_ID_CLAIM: "alice", KEY_FINGERPRINT_CLAIM: "fp-k-fire"}
    )
    ac_env.add_policy("alice", scopes=["hooks"])

    async def run() -> None:
        async with bind_execution_identity("k-fire", bound_fingerprint="fp-k-fire", door="schedule", owner=None):
            assert acting_principal() == "alice"
        assert acting_principal() is None

    asyncio.run(run())


def test_a_nested_scope_restores_the_outer_acting_principal() -> None:
    with execution_identity_scope(_ALICE):
        with execution_identity_scope(None):
            assert acting_principal() is None
        assert acting_principal() == "alice"
        with pytest.raises(RuntimeError, match="boom"), execution_identity_scope(DEPLOYMENT_IDENTITY):
            raise RuntimeError("boom")
        assert acting_principal() == "alice"
    assert acting_principal() is None


# -- the secret-read capability follows the firing KEY, never the triggerer -----


def test_a_non_admin_key_fire_is_refused_the_secret_capability_even_when_the_triggerer_was_admin(
    ac_env, bound_app
) -> None:
    # An admin request that triggers a fire must NOT lend the fire its secret capability:
    # a hook running under a NON-admin runs_as key would otherwise lift host secrets through
    # a secret-fenced primitive (e.g. a caller-chosen model endpoint). Gate on, the capability is the firing key's OWN
    # admin status — this key is scoped (not the admin discriminator), so it reads False
    # inside the bind regardless of the admin triggerer (the escalation guard), and the
    # triggerer's own capability is restored after the fire.
    ac_env.add_policy("k-fire", scopes=["hooks"], policy_data={KEY_FINGERPRINT_CLAIM: "fp-k-fire"})

    async def run() -> None:
        # The triggering request is an admin — secret-capable.
        outer = set_request_secret_capability(True)
        try:
            assert caller_may_read_secrets() is True
            async with bind_execution_identity("k-fire", bound_fingerprint="fp-k-fire", door="schedule", owner=None):
                # The fire never reads the triggerer's True — a non-admin key stays fenced.
                assert caller_may_read_secrets() is False
            # The outer request's own capability is unchanged after the fire.
            assert caller_may_read_secrets() is True
        finally:
            reset_request_secret_capability(outer)

    asyncio.run(run())


def test_an_admin_key_fire_reads_secret_capable(ac_env, bound_app) -> None:
    # The firing KEY is itself the admin discriminator (a condition-free ``"*"`` policy that
    # is not an owned key), so an admin who configured this schedule/hook may use
    # ``inject_env`` on the fire — the capability equals the running key's admin status.
    ac_env.add_policy("k-admin", scopes=["*"], policy_data={KEY_FINGERPRINT_CLAIM: "fp-k-admin"})

    async def run() -> None:
        assert caller_may_read_secrets() is False
        async with bind_execution_identity("k-admin", bound_fingerprint="fp-k-admin", door="schedule", owner=None):
            assert caller_may_read_secrets() is True
        # Restored to the fail-closed default after the fire.
        assert caller_may_read_secrets() is False

    asyncio.run(run())


def test_an_owned_key_of_a_conditioned_owner_fire_is_not_admin_capable(ac_env, bound_app) -> None:
    # A condition-free ``"*"`` key owned by a CONDITIONED (editor) owner inherits the
    # owner's jq base through the owner-condition conjunct — NOT admin, so its fire reads
    # False even though its raw scopes are ``"*"`` (the you-plus escalation stays closed).
    ac_env.add_policy(
        "k-owned",
        scopes=["*"],
        policy_data={OWNER_USER_ID_CLAIM: "alice", KEY_FINGERPRINT_CLAIM: "fp-k-owned"},
    )
    ac_env.add_policy("alice", scopes=["*"], condition={"content": '.request.method == "GET"'})

    async def run() -> None:
        async with bind_execution_identity("k-owned", bound_fingerprint="fp-k-owned", door="schedule", owner=None):
            assert caller_may_read_secrets() is False

    asyncio.run(run())


def test_an_owned_key_of_an_admin_owner_fire_is_admin_capable(ac_env, bound_app) -> None:
    # A condition-free ``"*"`` key owned by an ADMIN owner is admin because the owner is:
    # its fire reads the secret capability.
    ac_env.add_policy(
        "k-owned",
        scopes=["*"],
        policy_data={OWNER_USER_ID_CLAIM: "alice", KEY_FINGERPRINT_CLAIM: "fp-k-owned"},
    )
    ac_env.add_policy("alice", scopes=["*"])

    async def run() -> None:
        async with bind_execution_identity("k-owned", bound_fingerprint="fp-k-owned", door="schedule", owner=None):
            assert caller_may_read_secrets() is True

    asyncio.run(run())


@pytest.mark.parametrize(("owner_scopes", "role"), [(["*"], True), (["hooks"], False)], ids=["admin", "member"])
def test_an_owned_key_carries_its_owner_s_role_beside_its_own_narrowed_verdict(
    ac_env, bound_app, owner_scopes: list[str], role: bool
) -> None:
    ac_env.add_policy(
        "k-owned",
        scopes=["hooks"],
        policy_data={OWNER_USER_ID_CLAIM: "alice", KEY_FINGERPRINT_CLAIM: "fp-k-owned"},
    )
    ac_env.add_policy("alice", scopes=owner_scopes)

    identity = asyncio.run(build_execution_identity("k-owned", bound_fingerprint="fp-k-owned"))

    assert (identity.is_admin, identity.principal_is_admin) == (False, role)


def test_a_fire_resets_the_secret_capability_even_when_the_body_raises(ac_env, bound_app) -> None:
    ac_env.add_policy("k-fire", scopes=["hooks"], policy_data={KEY_FINGERPRINT_CLAIM: "fp-k-fire"})

    async def run() -> None:
        outer = set_request_secret_capability(True)
        try:
            with pytest.raises(RuntimeError, match="boom"):
                async with bind_execution_identity(
                    "k-fire", bound_fingerprint="fp-k-fire", door="schedule", owner=None
                ):
                    raise RuntimeError("boom")
            # The finally-reset restored the triggerer's capability on the exception path.
            assert caller_may_read_secrets() is True
        finally:
            reset_request_secret_capability(outer)

    asyncio.run(run())


def test_a_gate_off_fire_reads_secret_capable_like_the_synthetic_admin(monkeypatch: pytest.MonkeyPatch) -> None:
    # Gate off, every principal is the synthetic admin, so a fire reads secret-capable too
    # (no fence to fail closed on). The build reads no store when access control is off.

    set_execution_gate(monkeypatch, enable=False)

    async def run() -> None:
        assert caller_may_read_secrets() is False
        async with bind_execution_identity("k-fire", bound_fingerprint="fp-k-fire", door="schedule", owner=None):
            assert caller_may_read_secrets() is True
        # Restored to the fail-closed default after the fire.
        assert caller_may_read_secrets() is False

    asyncio.run(run())


# -- distinctness from the request-scope identity ------------------------------


def test_the_execution_identity_is_not_a_request_caller(ac_env, bound_app) -> None:
    # ``resolve_caller_identity`` reads only the three request-scope vars, never this one.
    ac_env.add_policy(
        "k-fire", scopes=["hooks"], policy_data={OWNER_USER_ID_CLAIM: "alice", KEY_FINGERPRINT_CLAIM: "fp-k-fire"}
    )
    ac_env.add_policy("alice", scopes=["hooks"])

    async def run() -> None:
        async with bind_execution_identity("k-fire", bound_fingerprint="fp-k-fire", door="schedule", owner=None):
            assert get_execution_identity() is not None
            assert acting_principal() == "alice"
            assert get_current_user_id() is None
            assert get_request_effective_scopes() is None
            assert get_request_identity_claims() is None
            assert resolve_caller_identity() == CallerIdentity(user_id=None, effective_scopes=None, claims=None)

    asyncio.run(run())


# -- the bind's refusals: one text, carrying the door and the cause ------------


def test_a_bind_naming_no_key_is_refused_with_the_door_and_the_cause(ac_env, bound_app) -> None:
    async def run() -> None:
        with pytest.raises(IdentityBindError) as refused:
            async with bind_execution_identity(None, bound_fingerprint=None, door="hook", owner=None):
                pytest.fail("the body must not run")  # pragma: no cover
        assert str(refused.value) == "the hook door's identity cannot be bound: it names no key"
        assert (refused.value.door, refused.value.cause) == ("hook", "it names no key")
        assert isinstance(refused.value, PermissionDeniedError)
        assert get_execution_identity() is None

    asyncio.run(run())


def test_a_bind_whose_key_names_no_fingerprint_is_refused(ac_env, bound_app) -> None:
    ac_env.add_policy("k-fire", scopes=["hooks"], policy_data={KEY_FINGERPRINT_CLAIM: "fp-k-fire"})

    async def run() -> None:
        with pytest.raises(IdentityBindError) as refused:
            async with bind_execution_identity("k-fire", bound_fingerprint=None, door="schedule", owner=None):
                pytest.fail("the body must not run")  # pragma: no cover
        assert str(refused.value) == "the schedule door's identity cannot be bound: its key names no fingerprint"

    asyncio.run(run())


def test_a_bind_whose_fingerprint_no_longer_matches_is_refused(ac_env, bound_app) -> None:
    ac_env.add_policy("svc", scopes=["hooks"], policy_data={KEY_FINGERPRINT_CLAIM: "F2"})

    async def run() -> None:
        with pytest.raises(IdentityBindError) as refused:
            async with bind_execution_identity("svc", bound_fingerprint="F1", door="trigger-link", owner=None):
                pytest.fail("the body must not run")  # pragma: no cover
        assert refused.value.cause == "its key no longer matches the bound identity"
        assert refused.value.door == "trigger-link"

    asyncio.run(run())


def test_a_bind_whose_owner_is_disabled_names_the_owner_by_its_role(ac_env, bound_app) -> None:
    ac_env.add_policy(
        "k-fire", scopes=["hooks"], policy_data={OWNER_USER_ID_CLAIM: "alice", KEY_FINGERPRINT_CLAIM: "fp-k-fire"}
    )
    ac_env.add_policy("alice", scopes=["hooks"], policy_data={"disabled": True})

    async def run() -> None:
        with pytest.raises(IdentityBindError) as refused:
            async with bind_execution_identity("k-fire", bound_fingerprint="fp-k-fire", door="schedule", owner=None):
                pytest.fail("the body must not run")  # pragma: no cover
        assert refused.value.cause == "its key's owner is disabled"

    asyncio.run(run())


def test_a_bind_of_a_disabled_account_names_it_a_principal(ac_env, bound_app) -> None:
    ac_env.add_policy("usr-alice", scopes=["hooks"], policy_data={"disabled": True})

    async def run() -> None:
        with pytest.raises(IdentityBindError) as refused:
            async with bind_execution_identity("usr-alice", bound_fingerprint="", door="continuation", owner=None):
                pytest.fail("the body must not run")  # pragma: no cover
        assert refused.value.cause == "its principal is disabled"

    asyncio.run(run())


def test_a_bind_of_an_account_with_no_policy_names_it_a_principal(ac_env, bound_app) -> None:
    async def run() -> None:
        with pytest.raises(IdentityBindError) as refused:
            async with bind_execution_identity("usr-ghost", bound_fingerprint="", door="continuation", owner=None):
                pytest.fail("the body must not run")  # pragma: no cover
        assert refused.value.cause == "its principal has no policy"

    asyncio.run(run())


def test_an_account_that_cannot_carry_authority_is_refused_as_a_principal(ac_env, bound_app) -> None:
    ac_env.add_policy("usr-alice", scopes=["hooks"], policy_data={"disabled": True})

    with pytest.raises(PermissionDeniedError) as refused:
        asyncio.run(build_execution_identity("usr-alice", bound_fingerprint=""))
    assert str(refused.value) == "access denied: principal 'usr-alice' is disabled"


def test_a_gate_off_bind_binds_the_deployment_identity_whatever_it_names(monkeypatch: pytest.MonkeyPatch) -> None:
    set_execution_gate(monkeypatch, enable=False)

    async def run() -> None:
        for runs_as, fingerprint in ((None, None), ("k-fire", "fp-k-fire")):
            async with bind_execution_identity(
                runs_as, bound_fingerprint=fingerprint, door="hook", owner=None
            ) as identity:
                assert identity is DEPLOYMENT_IDENTITY
                assert get_execution_identity() is DEPLOYMENT_IDENTITY
                assert acting_identity() == _acting_value(DEPLOYMENT_IDENTITY)
                assert acting_principal() == "deployment"
        assert get_execution_identity() is None
        assert acting_identity() is None

    asyncio.run(run())


# -- the platform acting for itself ---------------------------------------------


@pytest.mark.parametrize("enable", [True, False])
def test_the_internal_bind_binds_the_internal_principal_under_either_gate(
    monkeypatch: pytest.MonkeyPatch, enable: bool
) -> None:
    set_execution_gate(monkeypatch, enable=enable)

    async def run() -> None:
        async with bind_internal_identity() as identity:
            assert identity is INTERNAL_PRINCIPAL
            assert get_execution_identity() is INTERNAL_PRINCIPAL
            assert acting_identity() == _acting_value(INTERNAL_PRINCIPAL)
            assert acting_principal() is None
            # Nothing of the platform's own job reads host secrets.
            assert caller_may_read_secrets() is False
        assert get_execution_identity() is None

    asyncio.run(run())


# -- a door's rebuild: the bind's one text, its cause the defect's ------------


def test_a_door_s_rebuild_of_a_disabled_key_names_the_key_s_defect(ac_env, bound_app) -> None:
    ac_env.add_policy("k-fire", scopes=["hooks"], policy_data={"disabled": True, KEY_FINGERPRINT_CLAIM: "fp-k-fire"})
    with pytest.raises(IdentityBindError) as refused:
        asyncio.run(rebuild_door_identity("k-fire", door="engine"))
    assert str(refused.value) == "the engine door's identity cannot be bound: its key is disabled"


def test_a_door_s_rebuild_of_a_disabled_account_names_it_a_principal(ac_env, bound_app) -> None:
    ac_env.add_policy("usr-alice", scopes=["hooks"], policy_data={"disabled": True})
    with pytest.raises(IdentityBindError) as refused:
        asyncio.run(rebuild_door_identity("usr-alice", door="engine"))
    assert str(refused.value) == "the engine door's identity cannot be bound: its principal is disabled"


def test_a_door_s_rebuild_of_a_live_key_is_the_identity_the_rebuild_gives(ac_env, bound_app) -> None:
    ac_env.add_policy("k-fire", scopes=["hooks"], policy_data={KEY_FINGERPRINT_CLAIM: "fp-k-fire"})
    identity = asyncio.run(rebuild_door_identity("k-fire", door="engine"))
    assert identity == asyncio.run(rebuild_execution_identity("k-fire"))
    assert identity.key_fingerprint == "fp-k-fire"
