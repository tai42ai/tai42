"""The authenticated principal and the caller-identity/isolation helpers the request scope shares."""

from typing import TYPE_CHECKING

from fastmcp.server.auth import AccessToken
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from tai42_contract.access_control import UNIVERSAL_SCOPE
from tai42_contract.access_control.models import AccessPolicy, PrincipalKind

if TYPE_CHECKING:
    from tai42_skeleton.authz.identity import CallerIdentity

# The deployment's own principal, in both modes: the one principal with access control off; with it on, a
# principal row the platform seeds at boot.
DEPLOYMENT_PRINCIPAL = "deployment"
DEPLOYMENT_KIND: PrincipalKind = "deployment"

# Every id the platform itself writes into a field that otherwise holds a principal's or a key's id lies in this
# namespace, and no principal or key id does.
PLATFORM_PROVENANCE_PREFIX = "system:"

# The creator the platform writes on the deployment's own principal row.
DEPLOYMENT_CREATED_BY = f"{PLATFORM_PROVENANCE_PREFIX}boot"


class ReservedPrincipalIdError(ValueError):
    """A create naming a reserved identity: the deployment's own id or kind on another, or a provenance user id."""


class DeploymentPrincipalRemovalError(Exception):
    """A removal naming the deployment's own principal, the identity the stdio transport serves as: never removed."""

    def __init__(self) -> None:
        """Carry the one refusal text."""
        super().__init__(f"principal {DEPLOYMENT_PRINCIPAL!r} is the deployment's own and cannot be removed")


class DeploymentPrincipalAdminError(Exception):
    """A policy write that would make the deployment's own principal an admin: it never counts as one."""

    def __init__(self) -> None:
        """Carry the one refusal text."""
        super().__init__(f"principal {DEPLOYMENT_PRINCIPAL!r} is the deployment's own and is never made an admin")


def refuse_provenance_user_id(user_id: str) -> None:
    """Raise :class:`ReservedPrincipalIdError` when ``user_id`` lies in the platform's provenance namespace.

    A record under such an id would read as the platform's own act.
    """
    if user_id.startswith(PLATFORM_PROVENANCE_PREFIX):
        raise ReservedPrincipalIdError(
            f"user id {user_id!r} lies in the platform's reserved {PLATFORM_PROVENANCE_PREFIX!r} namespace"
        )


def refuse_reserved_principal_identity(user_id: str, kind: str) -> None:
    """Raise :class:`ReservedPrincipalIdError` unless a principal row of ``user_id`` and ``kind`` may exist.

    The deployment's own id and its kind belong together: either one on a row without the other is
    refused, as is an id in the provenance namespace.
    """
    if user_id == DEPLOYMENT_PRINCIPAL and kind != DEPLOYMENT_KIND:
        raise ReservedPrincipalIdError(f"principal id {user_id!r} is the deployment's own; choose another id")
    if kind == DEPLOYMENT_KIND and user_id != DEPLOYMENT_PRINCIPAL:
        raise ReservedPrincipalIdError(
            f"principal kind {DEPLOYMENT_KIND!r} is the deployment's own alone; {user_id!r} cannot take it"
        )
    refuse_provenance_user_id(user_id)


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
    a principal other than itself, that principal's role (``principal_is_admin`` on the identity)
    not an administrator's; an administrator's key is never restricted, whatever its own grants.
    It sees and touches ONLY the slice its OWN key's acts wrote — never its owner's, never a
    sibling owned key's.

    ``None`` therefore covers an administrator, an account acting as itself, the deployment's
    own identity, the internal principal and no bound identity. This helper is the one
    definition of "restricted" the whole codebase shares.
    """
    identity = bound_identity()
    if identity is None or identity.principal_is_admin:
        return None
    return acting_key()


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
