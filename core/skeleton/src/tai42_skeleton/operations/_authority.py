"""Caller resolution and the operations-layer authority rules keyed on it.

May THIS caller do that to THAT principal? Shared by the operation leaves, so it lives here
rather than in one of them: a leaf is popped from ``sys.modules`` and re-imported on reload,
and a rule held by one leaf and imported by another would leave the two holding different
module objects.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from tai42_contract.access_control import (
    KEY_FINGERPRINT_CLAIM,
    OWNER_USER_ID_CLAIM,
    UNIVERSAL_SCOPE,
)
from tai42_contract.access_control.models import AccessPolicy

from tai42_skeleton.access_control import management
from tai42_skeleton.access_control.policy import policy_enforcer, policy_is_empty
from tai42_skeleton.access_control.settings import access_control_settings
from tai42_skeleton.access_control.standing import StandingDenied, resolve_standing
from tai42_skeleton.access_control.user import DEPLOYMENT_PRINCIPAL
from tai42_skeleton.authz.execution import (
    RUNS_AS_NOT_HELD,
    KeyAuthorityError,
    RunsAsWriteError,
    assert_key_carries_authority,
    runs_as_to_bind,
)
from tai42_skeleton.authz.execution_evaluability import ExecutionConditionError, assert_runs_as_evaluable
from tai42_skeleton.authz.execution_identity import get_execution_identity
from tai42_skeleton.operations.errors import (
    BadRequestError,
    ForbiddenError,
    NotFoundError,
    OperationFailedError,
    PermissionDeniedError,
)

logger = logging.getLogger(__name__)


def owner_of(policy_data: Mapping[str, Any] | None) -> str | None:
    """Return the management/listing OWNER a principal's ``policy_data`` declares, or ``None``.

    ``None`` for a top-level (unowned) key or an absent/empty mapping. The one place the
    operations layer spells the ownership home, so every surface keying on it moves together
    if that home ever does.
    """
    return (policy_data or {}).get(OWNER_USER_ID_CLAIM)


@dataclass(frozen=True)
class Caller:
    """The acting principal of the current dispatch, resolved for the ownership rules."""

    caller_id: str | None
    policy: AccessPolicy
    is_admin: bool
    owner_claim: str | None


async def resolve_caller() -> Caller:
    """Resolve the ACTING identity of this dispatch and classify it for the ownership rules.

    The acting identity is the bound EXECUTION identity, which every door binds before its run
    starts; the request-scope caller is never read, so the gate can never key on one principal
    while the dispatch runs as another. ``caller_id`` is the bound identity's own id — the key
    that acted, or an account's own id.

    It is read through the SAME standing resolution every door uses, at the current policy
    version: ``owner_claim`` is the owner its OWN stored policy names, never the request-scope
    claims var, and ``is_admin`` is computed on the EFFECTIVE (owner-attenuated) policy: full
    effective scopes AND no condition on the key or its owner — role-holders carry ``["*"]``
    plus a jq condition, and an editor-minted condition-free owned key inherits its owner's jq
    base and so is denied admin. An identity that cannot carry authority (it lost its policy,
    was disabled, or its owner was, after the request was admitted) is refused 403, logged.

    Gate OFF ⇒ the ``deployment`` principal, an administrator (nothing to classify; the
    surfaces are already open). The internal principal, under either gate ⇒ the platform: no
    ``caller_id``, the universal scope, an administrator. Gate ON with NO identity bound is an
    invariant breach: RAISE the typed 500 rather than escalate silently, logging what was
    missing and answering generically — the typed error's text reaches the caller.
    """
    settings = access_control_settings()
    if not settings.enable:
        return Caller(
            caller_id=DEPLOYMENT_PRINCIPAL,
            policy=AccessPolicy(scopes=[UNIVERSAL_SCOPE]),
            is_admin=True,
            owner_claim=None,
        )

    execution_identity = get_execution_identity()
    if execution_identity is not None and execution_identity.is_internal:
        return Caller(caller_id=None, policy=AccessPolicy(scopes=[UNIVERSAL_SCOPE]), is_admin=True, owner_claim=None)
    caller_id = execution_identity.user_id if execution_identity is not None else None
    if caller_id is None:
        logger.error(
            "access_control: no acting identity is bound — every door binds one before its run starts; "
            "refusing to resolve an acting principal"
        )
        raise OperationFailedError("access_control: internal authority-resolution failure")

    enforcer = policy_enforcer(settings)
    version = await enforcer.current_policy_version()
    try:
        standing = await resolve_standing(enforcer, caller_id, version=version, verified_claims=None)
    except StandingDenied as denied:
        logger.error(  # noqa: TRY400 a refusal outcome with its reason, not an unexpected error — no traceback
            "access_control: acting principal %s cannot carry authority (%s on %s); refusing the operation",
            caller_id,
            denied.reason.value,
            denied.subject,
        )
        raise PermissionDeniedError("access denied: principal standing changed during the request") from denied
    return Caller(
        caller_id=caller_id,
        policy=standing.policy,
        is_admin=standing.is_admin,
        owner_claim=standing.owner,
    )


async def require_owned_by_caller(caller: Caller, user_id: str) -> None:
    """Assert a non-admin caller owns ``user_id``'s key, or raise.

    A non-admin caller may act only on a key whose stored management/listing owner
    (``policy_data[OWNER_USER_ID_CLAIM]``) is the caller. Raises ``NotFoundError`` for an
    unknown key and ``ForbiddenError`` for someone else's key.
    """
    body = await management.get_policy_body(user_id)
    if body is None:
        raise NotFoundError(f"user not found: {user_id!r}")
    if owner_of(body.get("policy_data")) != caller.caller_id:
        raise ForbiddenError("you may only act on API keys you own")


def require_admin(caller: Caller) -> None:
    """Admin-only gate for the control-plane surfaces (version history, rollback, role management).

    A version body carries the raw jq condition, and a rollback can restore a more-privileged
    definition. Raises ``ForbiddenError`` for a non-admin. Allows with access control off,
    where every caller resolves as admin.
    """
    if not caller.is_admin:
        raise ForbiddenError("this operation is restricted to administrators")


def _unevaluable_key_refusal(
    caller: Caller, key: str, policy: AccessPolicy, exc: ExecutionConditionError
) -> BadRequestError:
    """Build the 400 the bind door owes a caller whose runs_as key carries an unevaluable policy condition.

    Carries the scan's DIAGNOSTIC only when it is the caller's to read.
    The diagnostic quotes a RAW jq condition, which is store-secret, and the refusal may be
    about the key OR its owner. On a door reachable with ``hooks`` write alone, a non-admin
    would otherwise read its owner's id and condition excerpt out of a 400; that caller
    gets the principal and the rule, with the diagnostic logged server-side.
    """
    caller_may_read = caller.is_admin or (exc.principal == key and owner_of(policy.policy_data) == caller.caller_id)
    if caller_may_read:
        return BadRequestError(str(exc))
    logger.warning(
        "access_control: %r may not set runs_as key %r — the stored policy condition of %r is not "
        "token-free-evaluable: %s",
        caller.caller_id,
        key,
        exc.principal,
        exc,
    )
    return BadRequestError(
        f"the policy condition of {exc.principal!r} is not evaluable by a background execution; it must be "
        f"repaired before {key!r} can be set as runs_as"
    )


def _unfireable_key_refusal(caller: Caller, key: str, exc: KeyAuthorityError) -> BadRequestError:
    """Build the 400 the bind door owes a caller whose runs_as key cannot carry a fire at all.

    Names the failing PRINCIPAL only when that principal is the caller's to name.
    The refusal may be about the key or its OWNER. A caller that cleared pass-role by
    binding its OWN identity is not that owner and would otherwise read the owner's id out
    of a 400 on a door reachable with ``hooks`` write alone; it is told the defect and
    which side carries it, with the id logged server-side.
    """
    if caller.is_admin or exc.principal in (key, caller.caller_id):
        subject = f"runs_as key {key!r}" if exc.principal == key else f"owner {exc.principal!r} of runs_as key {key!r}"
        return BadRequestError(f"{subject} {exc.defect}, so no background execution can run under {key!r}")
    logger.warning(
        "access_control: %r may not set runs_as key %r — its owner %r %s",
        caller.caller_id,
        key,
        exc.principal,
        exc.defect,
    )
    return BadRequestError(
        f"the owner of runs_as key {key!r} {exc.defect}, so no background execution can run under it"
    )


async def assert_runs_as_bindable(caller: Caller, kind: str, runs_as: str | None, *, owner: str) -> str | None:
    """Assert ``caller`` may write a ``kind`` record owned by ``owner`` running as ``runs_as``; return the fingerprint.

    The write rule (:func:`~tai42_skeleton.authz.execution.runs_as_to_bind`) is applied first:
    with access control off the record names no key and ``None`` is returned — no key, no
    fingerprint. With it on ``runs_as`` must name a key of ``owner`` — the record's owner as the
    write leaves it — and the key's per-mint fingerprint is returned, server-derived. An absent
    key and another principal's key answer the one ``400``, so this door is no probe for api-key
    ids. An account named as the key is a 400: a stored record runs only as an api key.
    """
    key = runs_as_to_bind(kind, runs_as)
    if key is None:
        return None

    # One enforcer serves both halves, so the key's policy row the owner test reads is the one
    # the token-free scan asserts against rather than a second read of it.
    enforcer = policy_enforcer(access_control_settings())
    policy = await enforcer.get_policy(key)
    if policy_is_empty(policy) or (owner_of(policy.policy_data) or key) != owner:
        raise RunsAsWriteError(RUNS_AS_NOT_HELD)

    # Every mint stamps a fingerprint. A row without one is either an account, which a stored record
    # cannot run as, or a minted key that lost its anchor, which is corrupt.
    fingerprint = policy.policy_data.get(KEY_FINGERPRINT_CLAIM)
    if not isinstance(fingerprint, str) or not fingerprint:
        if await management.get_principal(key) is not None:
            raise BadRequestError(
                f"runs_as key {key!r} is an account, not an api key; a route, hook, trigger link or "
                "schedule runs as an api key, so set runs_as to an api key instead"
            )
        logger.error(
            "access_control: runs_as key %r has a policy but no %s claim; refusing to bind an unanchored record",
            key,
            KEY_FINGERPRINT_CLAIM,
        )
        raise OperationFailedError("access_control: internal key-fingerprint resolution failure")

    try:
        standing = await assert_key_carries_authority(enforcer, key, bound_fingerprint=fingerprint)
    except KeyAuthorityError as exc:
        raise _unfireable_key_refusal(caller, key, exc) from exc

    try:
        await assert_runs_as_evaluable(standing)
    except ExecutionConditionError as exc:
        raise _unevaluable_key_refusal(caller, key, policy, exc) from exc

    return fingerprint
