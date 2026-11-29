"""The record door's bind reads the key's principal against the record's owner as it is at the fire."""

from __future__ import annotations

import pytest

from tai42_skeleton.access_control.settings import AccessControlSettings
from tai42_skeleton.authz import execution as execution_module
from tai42_skeleton.authz.execution import IdentityBindError, bind_execution_identity
from tai42_skeleton.authz.execution_identity import get_execution_identity
from tai42_skeleton.authz.identity import DEPLOYMENT_IDENTITY, CallerIdentity

from .._fakes.ownership_check import set_ownership_gate

# Each minted key of this deployment and the principal it belongs to.
KEY_PRINCIPALS = {"key-alice": "alice", "key-bob": "bob"}


@pytest.fixture
def gate_on(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _build(key: str, *, bound_fingerprint: str) -> CallerIdentity:
        return CallerIdentity(
            user_id=key,
            principal=KEY_PRINCIPALS[key],
            key_fingerprint=bound_fingerprint,
        )

    monkeypatch.setattr(execution_module, "access_control_settings", lambda: AccessControlSettings(enable=True))

    set_ownership_gate(monkeypatch, enable=True)
    monkeypatch.setattr(execution_module, "build_execution_identity", _build)


async def test_a_key_of_the_owner_is_bound(gate_on: None):
    async with bind_execution_identity("key-alice", bound_fingerprint="fp", door="hook", owner="alice") as identity:
        assert identity.principal == "alice"
        assert get_execution_identity() is identity


async def test_a_key_of_another_principal_is_refused_in_the_door_form(gate_on: None):
    entered = False

    with pytest.raises(
        IdentityBindError,
        match=r"^the hook door's identity cannot be bound: runs_as names a key the owner does not hold$",
    ):
        async with bind_execution_identity("key-bob", bound_fingerprint="fp", door="hook", owner="alice"):
            entered = True

    assert not entered
    assert get_execution_identity() is None


async def test_a_door_whose_identity_is_no_records_names_no_owner(gate_on: None):
    async with bind_execution_identity("key-bob", bound_fingerprint="fp", door="continuation", owner=None) as identity:
        assert identity.principal == "bob"


async def test_with_access_control_off_the_deployment_is_bound_whatever_the_owner(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(execution_module, "access_control_settings", lambda: AccessControlSettings(enable=False))
    set_ownership_gate(monkeypatch, enable=False)

    async with bind_execution_identity(None, bound_fingerprint=None, door="hook", owner="deployment") as identity:
        assert identity is DEPLOYMENT_IDENTITY
