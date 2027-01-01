"""The caller-identity model the authorization checks decide on.

An identity is either the bound execution identity a run acts as
(:mod:`~tai42_skeleton.authz.execution_identity`) or the request-scope caller
(:func:`resolve_caller_identity`); a dispatch decided on a caller with no resolvable identity
(while access control is enabled) is denied fail-closed. The internal principal is the platform
acting for itself, bound by the jobs it starts for itself; every check allows it.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any

from tai42_contract.access_control import OWNER_USER_ID_CLAIM
from tai42_contract.access_control.context import get_current_user_id

from tai42_skeleton.access_control.deployment import DEPLOYMENT_PRINCIPAL
from tai42_skeleton.access_control.request_scopes import (
    get_request_effective_scopes,
    get_request_identity_claims,
    get_request_is_admin,
)


def acting_account(user_id: str, owner: str | None) -> str:
    """The account ``user_id`` acts as: its ``owner``, else itself."""
    return owner if owner is not None else user_id


@dataclass(frozen=True)
class CallerIdentity:
    """Who is dispatching an operation.

    ``user_id`` is the id the identity is built and rebuilt from: the minted key that acted,
    or an account's own id (``None`` = no resolvable identity). ``principal`` is the account
    the identity acts as: a minted key's owner, else ``user_id`` itself; ``None`` for the
    internal principal and for a request-scope identity. ``is_internal`` marks the
    platform-internal principal, which is always allowed.

    ``effective_scopes`` is the HTTP auth backend's already-decided scope set for
    this caller (owner-attenuated for an owned/delegated key), carried from the
    HTTP edge so the tool-edge check enforces the SAME scopes the HTTP edge
    did rather than re-deriving an owned key's unattenuated policy scopes. ``None``
    means no attenuation decision was carried — the check then falls back to the
    caller's own policy scopes, which for a non-owned key ARE the effective scopes.
    A request-scope identity always carries it (bound with the id); a built
    identity carries NONE, so the check re-derives its attenuation live from the key's and
    the owner's current policies at every dispatch.

    ``claims`` on an authenticated request is the caller's verified token claims,
    bound with the scopes, so the tool-edge check builds its jq context
    with the SAME ``.identity.*`` the HTTP backend uses, and asserts the owner reference
    (under ``OWNER_USER_ID_CLAIM``) equals the owner the caller's stored policy names. A
    built identity presents no token and carries a SYNTHETIC claim set from the key's
    stored ``policy_data`` — the owner reference alone, or ``{}`` when ownerless — until an
    authenticated request binds it, with the request's verified claims in their place.
    ``None`` means no caller was bound (read as an empty identity), the deployment's own
    identity, or the internal principal.

    ``is_admin`` is the auth backend's admin verdict for this caller
    (:func:`~tai42_skeleton.access_control.user.is_admin_policy` on the owner-attenuated
    effective policy) — the SAME discriminator the HTTP edge stamps on the request-scope
    principal, and a fire's secret-read capability. Computed server-side (never a client
    claim), so it cannot be forged, and it is not projected to any client-facing surface.
    ``False`` when the caller is not admin or no principal is bound.

    ``principal_is_admin`` is the role of the account the identity acts as, the one the isolation seam reads: carried
    from the principal's resolved standing, so a key whose own grants are narrower than its administrator's acts for an
    administrator. ``False`` on an identity that carries no principal.

    ``key_fingerprint`` is set ONLY on an identity the execution-identity builder
    built: the per-mint key identity the bind anchored to (``""`` for an account), carried so
    a capability dispatch's mid-turn liveness re-read asserts the SAME equality, and the mark
    the tool-edge check reads a built identity by. NEVER a jq-context claim, so it stays out
    of the ``.identity.*`` a condition sees. ``None`` otherwise.

    ``is_request`` marks a built identity an authenticated request bound: its ``claims`` are
    the request's verified ones, so a policy condition may read a sign-in detail. A built
    identity without the mark is a background run's.
    """

    user_id: str | None = None
    principal: str | None = None
    is_internal: bool = False
    effective_scopes: tuple[str, ...] | None = None
    claims: Mapping[str, Any] | None = None
    is_admin: bool = False
    principal_is_admin: bool = False
    key_fingerprint: str | None = None
    is_request: bool = False

    @property
    def acting_value(self) -> str:
        """The opaque value a plugin reads through ``acting_identity``: equal for equal rights alone.

        Encodes what the ownership and secret checks read of an identity. JSON keeps a missing name apart from
        an empty one and a name's own characters apart from the separators.
        """
        return json.dumps([self.user_id, self.principal, self.is_internal, self.is_admin, self.principal_is_admin])

    def past_request(self) -> CallerIdentity:
        """The identity work that outlives the request acts as: the built one, before the request bound it.

        The mark and the verified sign-in claims go; the owner reference, which the request's claims were
        asserted to share with the stored policy, stays. An identity no request bound is answered as it is.
        """
        if not self.is_request:
            return self
        claims = {name: value for name, value in (self.claims or {}).items() if name == OWNER_USER_ID_CLAIM}
        return replace(self, claims=claims, is_request=False)


# The platform-internal principal — always allowed.
INTERNAL_PRINCIPAL = CallerIdentity(is_internal=True)

# The one principal with access control off: the deployment's own account, an administrator
# with no key behind it.
DEPLOYMENT_IDENTITY = CallerIdentity(
    user_id=DEPLOYMENT_PRINCIPAL,
    principal=DEPLOYMENT_PRINCIPAL,
    is_admin=True,
    principal_is_admin=True,
    key_fingerprint="",
)


def resolve_caller_identity() -> CallerIdentity:
    """The external caller's identity at the current dispatch.

    Drawn from the request-user context and the effective-scopes context the access control
    middleware bound.

    ``user_id`` is ``None`` when no caller is bound — an unauthenticated external
    dispatch, which the authorization check denies while access control is enabled.
    ``effective_scopes`` is the owner-attenuated scope set the HTTP edge decided,
    ``claims`` the caller's verified token claims, and ``is_admin`` the backend's admin
    verdict — all bound as a set with the caller id on every authenticated request.
    """
    return CallerIdentity(
        user_id=get_current_user_id(),
        effective_scopes=get_request_effective_scopes(),
        claims=get_request_identity_claims(),
        is_admin=get_request_is_admin(),
    )
