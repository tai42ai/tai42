"""The authenticated principal and the caller-identity/isolation helpers the request scope shares."""

from typing import TYPE_CHECKING

from fastmcp.server.auth import AccessToken
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from tai42_contract.access_control import UNIVERSAL_SCOPE
from tai42_contract.access_control.models import AccessPolicy

if TYPE_CHECKING:
    from tai42_skeleton.authz.identity import CallerIdentity

# The one principal with access control off: the deployment's own account.
DEPLOYMENT_PRINCIPAL = "deployment"


class ReservedPrincipalIdError(ValueError):
    """A principal create naming :data:`DEPLOYMENT_PRINCIPAL`, the id that owns the deployment's own records."""

    def __init__(self) -> None:
        """Carry the one refusal text."""
        super().__init__(f"principal id {DEPLOYMENT_PRINCIPAL!r} is the deployment's own; choose another id")


def refuse_reserved_principal_id(user_id: str) -> None:
    """Raise :class:`ReservedPrincipalIdError` when ``user_id`` is the deployment's own principal id."""
    if user_id == DEPLOYMENT_PRINCIPAL:
        raise ReservedPrincipalIdError


def effective_scopes(key_scopes: list[str], owner_scopes: list[str]) -> list[str]:
    """The scopes an owned key actually carries: its own scopes ∩ the owner's CURRENT scopes.

    ``"*"`` behaves as "everything" on BOTH sides (``"*" ∩ X = X``). Three explicit cases: a ``"*"`` owner
    caps nothing (the key keeps its scopes); a ``"*"`` KEY under a scoped owner collapses to the owner's
    scopes (a plain membership filter would wrongly yield ``[]`` here); otherwise a plain intersection
    preserving the key's order.
    """
    if UNIVERSAL_SCOPE in owner_scopes:
        return list(key_scopes)
    if UNIVERSAL_SCOPE in key_scopes:
        return list(owner_scopes)
    owner_set = set(owner_scopes)
    return [scope for scope in key_scopes if scope in owner_set]


def is_admin_policy(policy: AccessPolicy, owner_policy: AccessPolicy | None) -> bool:
    """Whether the caller is ADMIN, computed on its EFFECTIVE (owner-attenuated) policy.

    This is the single spelling of "admin" every consumer shares (the key-management
    ownership rules, the capability projection, the fence exemption).

    Admin iff the EFFECTIVE scopes grant ``"*"`` AND the key's own condition is ``None``
    AND the owner's condition (when there is an owner) is ``None``. Attenuation combines
    only SCOPES, so a condition on EITHER side is enforced separately and must be absent
    for admin. Role-holders carry ``["*"]`` scopes plus a jq condition, so a scopes-only
    test would classify every editor/viewer as admin; and an editor-minted condition-free
    ``["*"]`` owned key is denied admin because it inherits its owner's jq base through the
    owner's condition (the you-plus escalation this conjunct closes). The owner's OWN key
    is admin because the owner is: both conditions are ``None`` and the effective scopes are
    ``"*"``. ``owner_policy`` is the owner's CURRENT stored policy (``None`` for a top-level
    principal), so the classification is byte-identical wherever it is used.
    """
    owner_scopes = owner_policy.scopes if owner_policy is not None else [UNIVERSAL_SCOPE]
    return (
        UNIVERSAL_SCOPE in effective_scopes(policy.scopes, owner_scopes)
        and policy.condition is None
        and (owner_policy is None or owner_policy.condition is None)
    )


class TaiUser(AuthenticatedUser):
    """The authenticated principal placed in the request scope on a fully successful auth + policy pass.

    Subclassing the mcp-SDK ``AuthenticatedUser`` is what makes the SDK's
    bearer-auth route gate (``RequireAuthMiddleware``, which admits a request only
    when ``isinstance(scope["user"], AuthenticatedUser)``) and its
    ``AuthContextMiddleware`` (which powers ``get_access_token()`` inside tools)
    recognize this authenticated principal on the main ``/mcp`` and ``/sse``
    endpoints and admit the request.

    ``fastmcp``'s ``AccessToken`` subclasses the mcp-SDK ``AccessToken`` that
    ``AuthenticatedUser.__init__`` expects, so the token the backend already holds
    is passed straight through. ``.token`` is retained for
    ``ResourceGuardMiddleware`` (which reads ``user.token.client_id``).
    """

    def __init__(self, token: AccessToken, is_admin: bool = False):
        """Wrap the resolved ``token`` and record whether the backend classified it as admin."""
        super().__init__(token)
        self.token = token
        # Whether this principal is the ADMIN discriminator (a condition-free ``"*"``
        # policy that is not an owned key — see :func:`is_admin_policy`). Computed
        # server-side by the auth backend from the resolved policy and stamped here, so
        # it cannot be forged by a provider claim. The resource guard reads it to admit a
        # super-admin to a path the application does not serve and no row maps (a registered
        # authed route resolves to the universal scope and never reaches that carve-out): a
        # root identity is never gated by a missing route (it can map one anyway, and it
        # typically meets the router's 404), so blocking it is a footgun, not security —
        # while every non-admin identity still fails closed there.
        self.is_admin = is_admin

    @property
    def identity(self) -> str:
        """The caller's identity — the token's ``client_id``."""
        return self.token.client_id


def bound_identity() -> "CallerIdentity | None":
    """The execution identity bound to the current run, ``None`` when none is bound.

    Imported at call time: ``authz`` reaches this module back through ``authz.check`` →
    ``access_control.policy`` → ``access_control.store`` → ``access_control.principals_mixin``.
    """
    from tai42_skeleton.authz.execution_identity import get_execution_identity

    return get_execution_identity()


def acting_principal() -> str | None:
    """The principal ACTING at the current dispatch — the account the bound identity acts as.

    A minted key acts as its owner, an account as itself, the deployment's own identity as
    :data:`DEPLOYMENT_PRINCIPAL`. ``None`` when no identity is bound or the bound one is the
    platform-internal principal. Read off the bound execution identity alone, never the
    request-scope caller: every request binds its identity before the route runs.
    """
    identity = bound_identity()
    return identity.principal if identity is not None else None


def acting_key() -> str | None:
    """The minted key ACTING at the current dispatch, read off the bound execution identity.

    ``None`` on an account-bound run (an account, the deployment's own identity), for the
    platform-internal principal and with no identity bound.
    """
    identity = bound_identity()
    if identity is None or identity.principal is None or identity.user_id == identity.principal:
        return None
    return identity.user_id


def restricted_identity() -> str | None:
    """The key a RESTRICTED caller is isolated to, or ``None`` when unrestricted.

    A restricted caller is a non-administrator's owned key: the bound identity's key acting as
    a principal other than itself, its admin verdict (:func:`is_admin_policy` on the
    owner-attenuated effective policy, carried on the identity) false. It sees and touches ONLY
    the slice belonging to (addressed to) its OWN key — never its owner's, never a sibling
    owned key's.

    ``None`` therefore covers an administrator, an account acting as itself, the deployment's
    own identity, the internal principal and no bound identity. This helper is the one
    definition of "restricted" the whole codebase shares.
    """
    identity = bound_identity()
    if identity is None or identity.is_admin or identity.principal in (None, identity.user_id):
        return None
    return identity.user_id


class CrossIdentityAudienceError(Exception):
    """A RESTRICTED caller tried to address an ``audience`` other than its own identity.

    The cross-identity inject/exfil attempt :func:`clamp_write_audience` rejects.

    It is an AUTHORIZATION denial, NOT input validation: a write door (``notify_user``)
    maps it to the same ``403``/``ForbiddenError`` the read-side answer door raises for
    the symmetric cross-identity read denial, so both boundary violations surface as
    403 — distinct from the blank-audience ``ValueError`` a door validates as a 400.
    Kept as an access-control domain exception (not the operations-layer
    ``ForbiddenError``) so this foundational module stays free of an upward operations
    dependency; the door owns the mapping.
    """


def clamp_write_audience(audience: str | None) -> str | None:
    """Scope the ``audience`` a write door may address to the caller's own slice.

    The WRITE-side dual of the isolation read clamps, for a write door (``ask`` /
    ``notify_user``).

    A RESTRICTED caller (:func:`restricted_identity` returns a non-None id — an owned
    key confined to its OWN slice) may address ONLY its own identity, so its writes
    land exclusively in its own isolation slice — the write-side guarantee the read
    clamps assume. ``audience is None`` is scoped to SELF (the owned key addresses its
    own slice), ``audience == own id`` passes unchanged, and ANY OTHER identity is a
    loud :class:`CrossIdentityAudienceError` (a cross-identity inject/exfil attempt
    through another identity's slice) — an AUTHORIZATION denial the write doors map to
    a ``403``, mirroring the read-side answer door, NOT the blank-audience
    ``ValueError``/400. An UNRESTRICTED caller (admin / system / a top-level principal's
    key / no bound principal at all) is returned unchanged — it may address any
    identity, or broadcast with ``audience is None``.

    Returns the audience the door must persist. A door runs its own blank-audience
    validation first; this clamp is in addition to it.
    """
    own = restricted_identity()
    if own is None:
        return audience
    if audience is None:
        return own
    if audience != own:
        raise CrossIdentityAudienceError("a restricted caller may address only its own identity")
    return audience


def request_identity() -> tuple[str | None, str | None]:
    """``(user_id, restricted)`` for the current caller, resolved once so a door never re-derives it.

    ``user_id`` is the bound identity's own id — the key that acted, or an account's own id —
    the id a record a later run rebinds from carries. The second element is the ISOLATION
    identity (:func:`restricted_identity`) — the key when restricted, else ``None``
    (unrestricted → full view); ``restricted is not None`` is the restricted test. Both are
    ``None`` when no identity is bound. When restricted, the two are the SAME id.
    """
    identity = bound_identity()
    return (identity.user_id if identity is not None else None), restricted_identity()
