"""Whether a principal can carry authority, and the jq passes its conditions run as — one rule for every door.

:func:`resolve_standing` is the one order every access-control door reads a principal in: its
policy exists, it is not disabled, a fire's bound key identity still holds, the owner its
STORED policy names is the owner a verified credential claims, and that owner exists and is
not disabled. Each door maps :class:`StandingDenied` onto its own wire answer.
:func:`jq_passes` builds the condition passes a request is enforced through from the same
:class:`Standing`: the principal's own, then the owner's when the owner carries a condition,
each over its own holder's live context (:func:`live_contexts`).
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from tai42_contract.access_control import DISABLED_CLAIM, KEY_FINGERPRINT_CLAIM, OWNER_USER_ID_CLAIM
from tai42_contract.access_control.models import AccessPolicy, JqAuthContext
from tai42_contract.template import TemplatedText

from tai42_skeleton.access_control.policy import PolicyEnforcer, policy_is_empty
from tai42_skeleton.access_control.policy_rows import ACCOUNT_ANCHOR_CLAIM
from tai42_skeleton.access_control.user import effective_scopes, is_admin_policy

if TYPE_CHECKING:
    from tai42_skeleton.app.route_registry.metadata import RouteMetadata

logger = logging.getLogger(__name__)


class StandingDenyReason(StrEnum):
    """Why a principal (or its owner) cannot carry authority."""

    NO_POLICY = "no_policy"
    DISABLED = "disabled"
    FINGERPRINT_MISMATCH = "fingerprint_mismatch"
    OWNER_MISMATCH = "owner_mismatch"
    OWNER_DISABLED = "owner_disabled"
    OWNER_NO_POLICY = "owner_no_policy"


# The refusal each standing defect answers to the caller it was resolved for. A fingerprint
# mismatch has none here: the tool edge answers it with the key authority refusal.
STANDING_REFUSALS = {
    StandingDenyReason.NO_POLICY: "access denied: principal has no policy",
    StandingDenyReason.DISABLED: "access denied: principal is disabled",
    StandingDenyReason.OWNER_MISMATCH: "access denied: owner claim does not match the stored owner",
    StandingDenyReason.OWNER_DISABLED: "access denied: owner is disabled",
    StandingDenyReason.OWNER_NO_POLICY: "access denied: owner has no policy",
}


class StandingDenied(Exception):  # noqa: N818 (a refusal outcome each door maps onto its own error)
    """A principal (or its owner) cannot carry authority. ``subject`` is the user id the defect is on."""

    def __init__(self, reason: StandingDenyReason, *, principal: str, subject: str) -> None:
        """Record the ``reason``, the ``principal`` resolved, and the ``subject`` carrying the defect."""
        super().__init__(f"principal {principal!r} cannot carry authority: {reason.value} on {subject!r}")
        self.reason = reason
        self.principal = principal
        self.subject = subject


@dataclass(frozen=True)
class Standing:
    """A principal resolved for a decision: its policy, the owner its stored policy names, and what both grant.

    ``is_admin`` is the verdict on the principal's own owner-capped grants; ``principal_is_admin`` the role of the
    account it acts as — its owner's own verdict, or ``is_admin`` where it names no owner.
    """

    principal: str
    policy: AccessPolicy
    owner: str | None
    owner_policy: AccessPolicy | None
    effective_scopes: list[str]
    is_admin: bool
    principal_is_admin: bool

    def condition_holders(self) -> list[tuple[str, AccessPolicy]]:
        """Whose policies' conditions a request must pass, in order: the principal's, then a conditioned owner's."""
        holders = [(self.principal, self.policy)]
        if self.owner is not None and self.owner_policy is not None and self.owner_policy.condition is not None:
            holders.append((self.owner, self.owner_policy))
        return holders


def account_anchor(policy: AccessPolicy) -> str:
    """What a binding to the account of ``policy`` anchors to: its per-create anchor, ``""`` for one with none."""
    anchor = policy.policy_data.get(ACCOUNT_ANCHOR_CLAIM)
    return anchor if isinstance(anchor, str) else ""


def _fingerprint_matches(policy: AccessPolicy, bound_fingerprint: str) -> bool:
    """Whether the LIVE ``policy`` still carries the identity a binding anchored to.

    A ``user_id`` is reusable, a key's across a revoke and a remint and an account's across a removal and a
    create; the identity is not, so neither ever inherits what was bound to the one before it. A minted key's is
    its per-mint fingerprint; an account's, never minted, its :func:`account_anchor`.

    An account with no anchor — the deployment's own principal, the first owner — binds and matches ``""``. Every
    other combination is fail-closed: a MINTED key's stored fingerprint never matches ``""`` or an account's
    anchor, and a bound value never matches a policy that has since lost or changed its own.

    A minted key whose stored ``policy_data`` fingerprint was stripped or emptied (store
    corruption, or an admin-only policy edit) reads as an account here and binds on the
    ephemeral rebuild seam; durable fire records captured a real fingerprint at write time and
    still refuse it.
    """
    stored = policy.policy_data.get(KEY_FINGERPRINT_CLAIM)
    if stored is None:
        return account_anchor(policy) == bound_fingerprint
    return stored == bound_fingerprint


async def resolve_standing(
    enforcer: PolicyEnforcer,
    user_id: str,
    *,
    version: int,
    verified_claims: Mapping[str, Any] | None,
    bound_fingerprint: str | None = None,
) -> Standing:
    """Resolve ``user_id`` at ``version``, raising :class:`StandingDenied` when it cannot carry authority.

    ``verified_claims`` are a verified credential's claims; when given, the owner they claim
    must equal the owner the stored policy names (both absent is equal). ``bound_fingerprint``
    is a fire's anchored key identity, asserted against the live policy when given. Store
    faults propagate unchanged.
    """
    policy = await enforcer.get_policy_at(user_id, version)
    if policy_is_empty(policy):
        raise StandingDenied(StandingDenyReason.NO_POLICY, principal=user_id, subject=user_id)
    if policy.policy_data.get(DISABLED_CLAIM) is True:
        raise StandingDenied(StandingDenyReason.DISABLED, principal=user_id, subject=user_id)
    if bound_fingerprint is not None and not _fingerprint_matches(policy, bound_fingerprint):
        raise StandingDenied(StandingDenyReason.FINGERPRINT_MISMATCH, principal=user_id, subject=user_id)

    owner = policy.policy_data.get(OWNER_USER_ID_CLAIM)
    if verified_claims is not None:
        claimed = verified_claims.get(OWNER_USER_ID_CLAIM)
        if claimed != owner:
            logger.error(
                "access_control: owner mismatch for %s — stored owner %r, verified credential owner %r; denying",
                user_id,
                owner,
                claimed,
            )
            raise StandingDenied(StandingDenyReason.OWNER_MISMATCH, principal=user_id, subject=user_id)

    owner_policy: AccessPolicy | None = None
    scopes = list(policy.scopes)
    if owner is not None:
        owner_policy = await enforcer.get_policy_at(owner, version)
        if owner_policy.policy_data.get(DISABLED_CLAIM) is True:
            raise StandingDenied(StandingDenyReason.OWNER_DISABLED, principal=user_id, subject=owner)
        if policy_is_empty(owner_policy):
            raise StandingDenied(StandingDenyReason.OWNER_NO_POLICY, principal=user_id, subject=owner)
        scopes = effective_scopes(policy.scopes, owner_policy.scopes)

    is_admin = is_admin_policy(policy, owner_policy)
    return Standing(
        principal=user_id,
        policy=policy,
        owner=owner,
        owner_policy=owner_policy,
        effective_scopes=scopes,
        is_admin=is_admin,
        principal_is_admin=is_admin if owner_policy is None else is_admin_policy(owner_policy, None),
    )


@dataclass(frozen=True)
class JqPass:
    """One condition pass: whose condition it is, the condition, and the jq context minus its request."""

    principal: str
    condition: TemplatedText | None
    base: dict[str, Any]

    def context_for(self, method: str | None, canonical_path: str, route: RouteMetadata | None) -> dict[str, Any]:
        """The full jq context for one request: the base with its ``.request``.

        ``.request`` carries ``method``, ``path`` (``canonical_path``) and ``self_service``: whether
        ``route``, the registered route the request resolves to, declares itself self-service —
        ``False`` for a request that resolves to none.
        """
        self_service = route is not None and route.self_service
        return {**self.base, "request": {"method": method, "path": canonical_path, "self_service": self_service}}


async def live_contexts(enforcer: PolicyEnforcer, standing: Standing) -> dict[str, dict[str, Any]]:
    """Each condition holder's live context by its user id, read fresh; a read fault propagates."""
    return {holder: await enforcer.get_live_context(holder) for holder, _ in standing.condition_holders()}


def jq_passes(
    standing: Standing,
    *,
    user_id: str,
    claims: Mapping[str, Any],
    contexts: Mapping[str, dict[str, Any]],
    scopes: list[str],
    now: float,
) -> list[JqPass]:
    """The condition passes a request by ``user_id`` runs, in order; each pass must admit it.

    The principal's own pass always, over ``scopes``; then the owner's pass — over the
    OWNER's policy data and scopes, so an owner condition reads the owner's policy — only
    when the owner carries a condition. Each pass reads its holder's entry of ``contexts``
    (:func:`live_contexts`). Two passes are an AND; their jq is never spliced.
    """

    def _base(holder: str, policy: AccessPolicy) -> dict[str, Any]:
        return JqAuthContext(
            sub=user_id,
            scopes=list(scopes if policy is standing.policy else policy.scopes),
            identity=dict(claims),
            policy=policy.policy_data,
            context=contexts[holder],
            request={},
            system={"time": now},
        ).model_dump()

    return [
        JqPass(principal=holder, condition=policy.condition, base=_base(holder, policy))
        for holder, policy in standing.condition_holders()
    ]
