"""The record door's bind reads the key's principal against the record's owner as it is at the fire."""

from __future__ import annotations

import pytest
from tai42_contract.access_control import KEY_FINGERPRINT_CLAIM, OWNER_USER_ID_CLAIM

from tai42_skeleton.authz.execution import bind_execution_identity
from tai42_skeleton.authz.execution_identity import get_execution_identity
from tai42_skeleton.authz.identity import DEPLOYMENT_IDENTITY
from tai42_skeleton.authz.refusals import IdentityBindError

from .._fakes.access_control_gate import set_execution_gate

_NOT_HELD = r"^the hook door's identity cannot be bound: runs_as names a key the owner does not hold$"


def _seed(ac_env, *, disabled: frozenset[str] = frozenset(), removed: frozenset[str] = frozenset()) -> None:
    """Seed two principals, each holding one minted key; ids in ``disabled`` are disabled, ids in ``removed`` absent."""
    for principal in ("alice", "bob"):
        key = f"key-{principal}"
        if principal not in removed:
            ac_env.add_policy(principal, scopes=["hooks"], policy_data={"disabled": principal in disabled})
        if key in removed:
            continue
        ac_env.add_policy(
            key,
            scopes=["hooks"],
            policy_data={
                OWNER_USER_ID_CLAIM: principal,
                KEY_FINGERPRINT_CLAIM: f"fp-{principal}",
                "disabled": key in disabled,
            },
        )


@pytest.fixture
def keys(ac_env, bound_app) -> None:
    """Two live principals, each holding one live minted key."""
    _seed(ac_env)


async def _refused(runs_as: str, *, owner: str) -> None:
    entered = False
    with pytest.raises(IdentityBindError, match=_NOT_HELD):
        async with bind_execution_identity(runs_as, bound_fingerprint="fp-bob", door="hook", owner=owner):
            entered = True
    assert not entered
    assert get_execution_identity() is None


async def test_a_key_of_the_owner_is_bound(keys: None):
    async with bind_execution_identity(
        "key-alice", bound_fingerprint="fp-alice", door="hook", owner="alice"
    ) as identity:
        assert identity.principal == "alice"
        assert get_execution_identity() is identity


async def test_a_key_of_another_principal_is_refused_in_the_door_form(keys: None):
    await _refused("key-bob", owner="alice")


async def test_a_passed_record_of_a_disabled_former_owner_is_refused_as_a_key_the_owner_does_not_hold(
    ac_env, bound_app
):
    _seed(ac_env, disabled=frozenset({"bob"}))

    await _refused("key-bob", owner="alice")


async def test_a_passed_record_of_a_disabled_former_key_is_refused_as_a_key_the_owner_does_not_hold(ac_env, bound_app):
    _seed(ac_env, disabled=frozenset({"key-bob"}))

    await _refused("key-bob", owner="alice")


async def test_a_passed_record_of_a_removed_former_owner_is_refused_as_a_key_the_owner_does_not_hold(ac_env, bound_app):
    _seed(ac_env, removed=frozenset({"bob", "key-bob"}))

    await _refused("key-bob", owner="alice")


async def test_a_key_its_live_owner_revoked_is_refused_as_a_key_the_owner_does_not_hold(ac_env, bound_app):
    _seed(ac_env, removed=frozenset({"key-alice"}))

    await _refused("key-alice", owner="alice")


async def test_the_owners_own_disabled_key_is_refused_by_its_standing(ac_env, bound_app):
    _seed(ac_env, disabled=frozenset({"key-alice"}))

    with pytest.raises(IdentityBindError, match=r"^the hook door's identity cannot be bound: its key is disabled$"):
        async with bind_execution_identity("key-alice", bound_fingerprint="fp-alice", door="hook", owner="alice"):
            pytest.fail("the body of a refused bind is entered")


async def test_a_door_whose_identity_is_no_records_names_no_owner(keys: None):
    async with bind_execution_identity(
        "key-bob", bound_fingerprint="fp-bob", door="continuation", owner=None
    ) as identity:
        assert identity.principal == "bob"


async def test_with_access_control_off_the_deployment_is_bound_whatever_the_owner(monkeypatch: pytest.MonkeyPatch):
    set_execution_gate(monkeypatch, enable=False)

    async with bind_execution_identity(None, bound_fingerprint=None, door="hook", owner="deployment") as identity:
        assert identity is DEPLOYMENT_IDENTITY
