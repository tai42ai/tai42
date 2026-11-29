"""The isolation layer reads the bound EXECUTION identity alone, never the request-scoped caller.

``restricted_identity`` and ``request_identity`` resolve the identity the tool-dispatch seam
authorized the call against, so a fire is confined to the KEY it runs as. A Starlette
``BackgroundTask`` runs inside the triggering request's contextvar context, so those vars are
still the ringer's while the fire runs; they are never read. The identities bound below are
shaped as ``build_execution_identity`` builds them.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

import pytest
from tai42_contract.access_control import OWNER_USER_ID_CLAIM
from tai42_contract.access_control.context import reset_request_user_id, set_request_user_id

from tai42_skeleton.access_control.request_scopes import (
    reset_request_identity_claims,
    set_request_identity_claims,
)
from tai42_skeleton.access_control.user import (
    CrossIdentityAudienceError,
    clamp_write_audience,
    request_identity,
    restricted_identity,
)
from tai42_skeleton.authz.execution_identity import reset_execution_identity, set_execution_identity
from tai42_skeleton.authz.identity import DEPLOYMENT_IDENTITY, CallerIdentity


@contextmanager
def _fire(identity: CallerIdentity) -> Iterator[None]:
    """Bind ``identity`` as the current fire's execution identity, released on exit."""
    token = set_execution_identity(identity)
    try:
        yield
    finally:
        reset_execution_identity(token)


@contextmanager
def _triggering_caller(own_id: str, owner: str | None) -> Iterator[None]:
    """Bind a request-scope caller — whose live contextvars a ``BackgroundTask`` fire
    inherits. ``owner`` is its owner claim; ``None`` means ownerless and unrestricted."""
    claims = {OWNER_USER_ID_CLAIM: owner} if owner is not None else {"src": "stub"}
    claims_token = set_request_identity_claims(claims)
    uid_token = set_request_user_id(own_id)
    try:
        yield
    finally:
        reset_request_user_id(uid_token)
        reset_request_identity_claims(claims_token)


def _owned_key(key: str = "k-fire", owner: str = "alice") -> CallerIdentity:
    return CallerIdentity(
        user_id=key, principal=owner, effective_scopes=("notifications",), claims={OWNER_USER_ID_CLAIM: owner}
    )


def _ownerless_key(key: str = "k-fire") -> CallerIdentity:
    return CallerIdentity(user_id=key, principal=key, effective_scopes=("notifications",), claims={})


def _admin_owned_key(key: str = "k-admin", owner: str = "root") -> CallerIdentity:
    # An owner's OWN admin key: identity-first stamps an owner claim on it, yet the backend
    # classified it admin, so it is never confined to its slice.
    return CallerIdentity(
        user_id=key, principal=owner, effective_scopes=("*",), claims={OWNER_USER_ID_CLAIM: owner}, is_admin=True
    )


# -- a fire is isolated to the key it runs as ---------------------------------


def test_owned_runs_as_key_is_restricted_to_itself() -> None:
    # The owner claim MARKS the fire restricted, but it is confined to the KEY's own id.
    with _fire(_owned_key(owner="alice")):
        assert restricted_identity() == "k-fire"
        assert request_identity() == ("k-fire", "k-fire")


def test_ownerless_runs_as_key_is_unrestricted_and_attributed_to_itself() -> None:
    # Unrestricted, but its writes are still attributed to the KEY.
    with _fire(_ownerless_key()):
        assert restricted_identity() is None
        assert request_identity() == ("k-fire", None)


def test_admin_owned_key_fire_is_unrestricted_despite_its_owner_claim() -> None:
    # Identity-first stamps an owner claim on the owner's OWN admin key, but an admin is
    # never restricted, so it keeps the full view and may address anyone.
    with _fire(_admin_owned_key()):
        assert restricted_identity() is None
        assert request_identity() == ("k-admin", None)
        assert clamp_write_audience(None) is None
        assert clamp_write_audience("victim") == "victim"


def test_admin_owned_key_fire_stays_unrestricted_under_a_restricted_triggering_caller() -> None:
    # Precedence AND the admin rule together: a restricted ringer's inherited context must
    # not confine the admin fire, and its owner claim must not either.
    with _triggering_caller("k-bob", owner="bob"), _fire(_admin_owned_key()):
        assert restricted_identity() is None
        assert request_identity() == ("k-admin", None)


def test_gate_off_deployment_identity_is_unrestricted() -> None:
    # With the gate off the identity is the deployment's own, an administrator acting as
    # itself, so there is nothing to restrict.
    with _fire(DEPLOYMENT_IDENTITY):
        assert restricted_identity() is None
        assert request_identity() == ("deployment", None)


# -- precedence over an inherited request context (the BackgroundTask door) ----


def test_owned_fire_isolates_as_the_key_not_the_triggering_caller() -> None:
    # A foreign caller rang the trigger door, so its request-scope vars are still bound in
    # the inherited context; a fallback would write the fire's records into that caller's island.
    with _triggering_caller("k-bob", owner="bob"), _fire(_owned_key(owner="alice")):
        assert restricted_identity() == "k-fire"
        assert request_identity() == ("k-fire", "k-fire")


def test_ownerless_fire_is_unrestricted_even_under_a_restricted_triggering_caller() -> None:
    # Precedence, not fallback: the inherited context is a RESTRICTED caller's, yet the
    # ownerless fire stays unrestricted and attributed to the key.
    with _triggering_caller("k-bob", owner="bob"), _fire(_ownerless_key()):
        assert restricted_identity() is None
        assert request_identity() == ("k-fire", None)


def test_owned_fire_isolates_as_the_key_under_an_unrestricted_triggering_caller() -> None:
    # The mirror: an unrestricted ringer must not open the owned fire's island either.
    with _triggering_caller("k-bob", owner=None), _fire(_owned_key(owner="alice")):
        assert restricted_identity() == "k-fire"
        assert request_identity() == ("k-fire", "k-fire")


# -- the write clamp under a fire ---------------------------------------------


def test_write_clamp_scopes_an_owned_fire_to_its_own_slice() -> None:
    with _triggering_caller("k-bob", owner="bob"), _fire(_owned_key(owner="alice")):
        # An unset audience is scoped to the KEY's own slice.
        assert clamp_write_audience(None) == "k-fire"
        assert clamp_write_audience("k-fire") == "k-fire"
        # Every other identity, owner and ringer included, is a cross-identity inject.
        for foreign in ("alice", "k-bob", "victim"):
            with pytest.raises(CrossIdentityAudienceError):
                clamp_write_audience(foreign)


def test_write_clamp_leaves_an_ownerless_fire_unclamped() -> None:
    with _fire(_ownerless_key()):
        assert clamp_write_audience("victim") == "victim"
        assert clamp_write_audience(None) is None


# -- the request-scope caller is never a stand-in ---------------------------------


def test_no_execution_identity_never_falls_back_to_the_request_caller() -> None:
    with _triggering_caller("k-bob", owner="bob"):
        assert restricted_identity() is None
        assert request_identity() == (None, None)
        assert clamp_write_audience("victim") == "victim"


def test_no_principal_bound_at_all_is_unrestricted() -> None:
    assert restricted_identity() is None
    assert request_identity() == (None, None)
    assert clamp_write_audience("victim") == "victim"


def test_a_released_fire_leaves_nothing_bound() -> None:
    # The isolation lasts exactly as long as the binding.
    with _fire(_owned_key()):
        assert restricted_identity() == "k-fire"
    assert restricted_identity() is None
