"""The access-control backend: a request's credential verified to a caller with its standing, and its policy decided.

The two are separate steps because the policy decision renders stored conditions as the
caller: :class:`~tai42_skeleton.access_control.decision.AccessDecisionMiddleware` binds the
caller's execution identity between them and keeps it bound over the route.
"""

import logging
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from fastmcp.server.auth import AccessToken
from starlette.authentication import AuthCredentials, AuthenticationError
from starlette.requests import HTTPConnection
from tai42_contract.access_control import API_KEY_HEADER
from tai42_contract.access_control.context import reset_request_resource, set_request_resource

from tai42_skeleton.access_control.advertised import advertised_authorization_servers, mcp_resource_url
from tai42_skeleton.access_control.path_canon import (
    MalformedPathError,
    canonicalize_path,
    request_routed_path,
    sent_path_is_canonical,
)
from tai42_skeleton.access_control.policy import PolicyEnforcer, policy_enforcer, render_condition
from tai42_skeleton.access_control.role_gate import DenialCause, resolve_route_meta
from tai42_skeleton.access_control.role_grants import role_level_decision_for_route
from tai42_skeleton.access_control.settings import AccessControlSettings
from tai42_skeleton.access_control.standing import (
    Standing,
    StandingDenied,
    StandingDenyReason,
    jq_passes,
    live_contexts,
    resolve_standing,
)
from tai42_skeleton.access_control.user import TaiUser
from tai42_skeleton.access_control.verifier import AccessControlVerifier, is_always_public_prefix
from tai42_skeleton.app.mcp_endpoints import mcp_endpoint_for
from tai42_skeleton.app.reload_gate import REJECT_MESSAGE, reload_gate
from tai42_skeleton.app.route_registry.metadata import RouteMetadata
from tai42_skeleton.authz.condition_view import bound_conditions_view

logger = logging.getLogger(__name__)


@dataclass
class _AuthorizedPolicy:
    """The principal resolved for a request: its standing, the fresh live contexts, and the policy version read once.

    The standing carries the caller's and the owner's policies and the effective owner-attenuated
    scopes the request is enforced and finalized with; every later term of the decision keys on
    ``version``.
    """

    standing: Standing
    contexts: dict[str, dict[str, Any]]
    version: int


@dataclass(frozen=True)
class AuthenticatedCaller:
    """A request's verified caller with its standing, before its policy is decided.

    ``credentials`` and ``user`` carry the effective (owner-attenuated) scopes and the admin
    verdict the request is finalized with; ``canonical_path`` is the path the conditions read,
    ``routed_path`` the form its route is resolved from.
    """

    credentials: AuthCredentials
    user: TaiUser
    canonical_path: str
    routed_path: str
    authorized: _AuthorizedPolicy


# The server-side log line each standing refusal writes, formatted with the principal and the
# subject the defect is on (the client always reads "Access Denied"); an owner mismatch is
# logged by the resolver itself.
_STANDING_DENY_LOG = {
    StandingDenyReason.NO_POLICY: "access_control: denied principal %s — no policy",
    StandingDenyReason.DISABLED: "access_control: denied disabled principal %s",
    StandingDenyReason.OWNER_DISABLED: "access_control: denied owned key %s — owner %s is disabled",
    StandingDenyReason.OWNER_NO_POLICY: "access_control: denied owned key %s — owner %s has no policy",
}


def _log_standing_denial(denied: StandingDenied) -> None:
    message = _STANDING_DENY_LOG.get(denied.reason)
    if message is None:
        return
    if denied.reason in (StandingDenyReason.OWNER_DISABLED, StandingDenyReason.OWNER_NO_POLICY):
        logger.warning(message, denied.principal, denied.subject)
    else:
        logger.warning(message, denied.principal)


def extract_credential_candidates(conn) -> list[str]:
    """Every presented credential candidate in the backend's priority order.

    ``Authorization`` Bearer (or a raw ``Authorization`` value with no scheme) first, then the api-key header.
    Returns the FULL list, not the first match — the logout dispatcher fans out over all of them so a stale
    value in one header cannot hide a live session in the other. Any non-bearer scheme (Basic, Digest, …)
    is never a candidate.
    """
    candidates: list[str] = []

    auth_header = conn.headers.get("Authorization")
    if auth_header:
        scheme, _, token = auth_header.partition(" ")
        if not token:
            # No scheme at all — the whole header is a raw credential.
            candidates.append(scheme)
        elif scheme.lower() == "bearer":
            token = token.strip()
            if token:
                candidates.append(token)

    api_key = conn.headers.get(API_KEY_HEADER)
    if api_key:
        candidates.append(api_key)

    return candidates


class AuthorizationError(AuthenticationError):
    """An already-authenticated caller is denied access.

    Either the policy condition rejected them or the policy decision could not be completed.

    It subclasses ``AuthenticationError`` so the decision middleware routes it through
    ``on_error`` like any refusal, but the distinct type lets the error handler render it as
    403 (authenticated but forbidden) rather than 401.

    ``principal`` is the caller refused, named on the refusal's audit line.

    ``cause`` is the INTERNAL denial cause (a ``DenialCause``) for debugging/logging —
    it never reaches the client body (the external response stays a generic 403 that
    leaks nothing), so a fenced-route denial and a per-tag level-miss are internally
    distinguishable while the wire response is unchanged.
    """

    def __init__(self, *args: object, principal: str, cause: DenialCause | None = None) -> None:
        """Store the refused ``principal`` and the internal ``cause`` (a :class:`DenialCause`) with the error args."""
        super().__init__(*args)
        self.principal = principal
        self.cause = cause


class CredentialCheckUnavailableError(AuthenticationError):
    """No presented credential could be verified, and an identity provider failed on one of them.

    Whether that credential is valid is unknown. It subclasses ``AuthenticationError``, so access
    stays closed and the decision middleware routes it through ``on_error``, where it is
    answered 503 rather than the 401 of an invalid credential.
    """


class IdentityProviderUnavailableError(Exception):
    """The live serving core holds no identity provider, or none under a configured provider name.

    Distinct from an invalid credential (a resolved provider returning no identity): only THIS class is
    treated as a reload-window transient while a reload body holds the reload gate; a bad key stays a 401 in every case.
    Outside a reload it is a provider failure like any other.
    """


class ReloadInProgressError(AuthenticationError):
    """Authentication could not resolve its providers because a reload holds the gate.

    Subclasses ``AuthenticationError`` so the decision middleware routes it through
    ``on_error``, where the handler renders the shared retriable ``reloading``
    envelope (HTTP 503) instead of a spurious 401 — the run surface's contract, now
    honored on the auth path that runs before it.
    """


def _declared_pre_auth(routed: str, method: str | None) -> bool:
    """Whether the registered route ``(routed, method)`` resolves to is public and declares ``pre_auth``.

    Read through the handler index the tool edge, the resource guard and the projection resolve
    routes by. A path the index refuses to reason about (an encoded slash off a route that is
    not raw-path-matched) is not such a route: its credential is verified.
    """
    try:
        meta = resolve_route_meta(routed, method)
    except MalformedPathError:
        return False
    return meta is not None and meta.public and meta.pre_auth


def _request_resource(scope: Mapping[str, Any], canonical_path: str | None) -> str | None:
    """The public URL of the MCP endpoint the request addresses, for the identity providers to bind a token to.

    Set only when the deployment advertises an authorization server, the canonical path
    addresses an MCP endpoint, AND the path as sent is that canonical path (at most one trailing
    slash apart): the router serves the path as sent, so a spelling the canonical form
    decodes carries no MCP endpoint's resource. ``None`` otherwise.
    """
    if canonical_path is None:
        return None
    endpoint = mcp_endpoint_for(canonical_path)
    if endpoint is None or not sent_path_is_canonical(scope) or not advertised_authorization_servers():
        return None
    return mcp_resource_url(endpoint)


class AccessControlAuthBackend:
    """Verifies a request's credential to an :class:`AuthenticatedCaller`, and decides that caller's policy."""

    def __init__(self, verifier: AccessControlVerifier, settings: AccessControlSettings):
        """Bind the credential ``verifier`` and access-control ``settings``."""
        self.verifier = verifier
        self.settings = settings

    @property
    def enforcer(self) -> PolicyEnforcer:
        """The process's policy enforcer for this backend's settings, shared with every other decision site."""
        return policy_enforcer(self.settings)

    async def _get_access_token(self, conn):
        candidates = extract_credential_candidates(conn)

        # Case A: No credentials provided at all -> Return None (Handled as Unauthenticated by caller)
        if not candidates:
            return None

        # Case B: Credentials provided -> Try to verify them in order
        failure: Exception | None = None
        for token in candidates:
            try:
                access_token = await self.verifier.verify_token(token)
                if access_token:
                    return access_token
            except IdentityProviderUnavailableError as e:
                # The live serving core holds no provider to verify with. While a reload
                # holds the gate, the answer is the retriable "reloading" one the run
                # surface gives. Only THIS precise class gets the gate check; outside a
                # reload a missing provider is a real fault and fails closed exactly
                # like any verification error below.
                if reload_gate.reloading:
                    raise ReloadInProgressError(REJECT_MESSAGE) from e
                logger.exception("access_control: identity provider unavailable with no reload in progress")
                failure = e
            except Exception as e:
                # Fail-closed: a verification error never grants access. Try the next
                # candidate; if every candidate is exhausted the loop falls through to
                # a raise below (deny), so an error here can only ever lead to denial,
                # never to allow.
                logger.exception("access_control: token verification errored")
                failure = e

        # Case C: Credentials were provided, but NONE were verified -> deny loudly. One a
        # provider failed on may be valid, so it is not answered as an invalid key.
        if failure is not None:
            raise CredentialCheckUnavailableError("a presented credential could not be checked") from failure
        raise AuthenticationError("Invalid API key")

    def _is_pre_auth_surface(self, routed: str | None, method: str | None) -> bool:
        """Whether the request ``(routed, method)`` is a pre-authentication surface.

        A registered public route declaring ``pre_auth=True``, or a path under an operator's
        always-public prefix — asked over the SAME routed form
        the resource guard resolves on. A malformed path (``routed is None``) is NOT this
        surface: it falls through to the credential path and is denied downstream, never
        admitted unauthenticated on a shape the guard itself refuses to reason about.
        """
        if routed is None:
            return False
        return is_always_public_prefix(routed, self.settings) or _declared_pre_auth(routed, method)

    async def authenticate(self, conn: HTTPConnection) -> AuthenticatedCaller | None:
        """Resolve the connection's credential to its caller and standing, ``None`` for an unauthenticated request.

        A bad credential raises ``AuthenticationError``, one no provider could check
        :class:`CredentialCheckUnavailableError`, a caller with no standing
        :class:`AuthorizationError`. The caller's policy is not decided here: :meth:`decide_policy`
        does, under the caller's bound identity.
        """
        # The canonical request path, from the RAW target so a record ``{key}``'s encoded
        # slash stays ONE segment — the SAME form the router and the resource guard reason
        # on. A malformed target has no canonical form (``None``): not the login surface,
        # and denied below if it reaches the authenticated path.
        try:
            routed = request_routed_path(conn.scope)
            canonical_path = canonicalize_path(routed)
        except MalformedPathError:
            logger.warning(
                "access_control: request path is malformed (NUL/control/backslash, non-ASCII, or an empty or "
                "dot segment) — "
                "not admitting it as the pre-auth login surface"
            )
            routed = canonical_path = None

        # 0. Pre-auth surface: ignore any presented credential outright. Identity is never
        # needed here, and this middleware runs BEFORE the resource guard's public
        # short-circuit — so verifying a stale ``tai-sess-``/``sk-`` token would 401 the
        # login/recovery door that replaces it. No verification, no provider I/O. Any other
        # public route still verifies a presented credential: it keeps the caller's identity.
        if self._is_pre_auth_surface(routed, conn.scope.get("method")):
            return None

        # 1. Resolve Identity
        # This will either return a token, return None (participant), or raise AuthenticationError (bad token).
        # The provider chain runs with the request resource bound, and only for the chain.
        resource_token = set_request_resource(_request_resource(conn.scope, canonical_path))
        try:
            access_token = await self._get_access_token(conn)
        finally:
            reset_request_resource(resource_token)

        if not access_token:
            return None

        user_id = access_token.client_id

        # An authenticated request whose path has no canonical form is denied fail-closed:
        # every downstream term (jq fences, per-tag level) reasons on the canonical path,
        # so a shape the guard refuses to canonicalize can never be authorized.
        if routed is None or canonical_path is None:
            logger.warning("access_control: denied principal %s — malformed request path", user_id)
            raise AuthorizationError("Access Denied", principal=user_id)

        authorized = await self._resolve_authorized_policy(access_token, user_id)
        standing = authorized.standing

        # Finalize with the effective scopes, stamping the admin discriminator so the
        # resource guard can admit a super-admin to a path the app does not serve and no row
        # maps (a registered authed route resolves to the universal scope, not that carve-out).
        # Admin is computed on the EFFECTIVE (owner-attenuated) policy — the key's scopes capped
        # by the owner's and both conditions ``None`` — the SAME predicate the projection, key
        # management, and the fence exemption share, so the guard's verdict is byte-identical
        # and an owned condition-free ``["*"]`` key fails CLOSED (it inherits its owner's jq
        # base through the owner's condition).
        access_token.scopes = standing.effective_scopes
        return AuthenticatedCaller(
            credentials=AuthCredentials(scopes=standing.effective_scopes),
            user=TaiUser(access_token, is_admin=standing.is_admin),
            canonical_path=canonical_path,
            routed_path=routed,
            authorized=authorized,
        )

    async def decide_policy(self, conn: HTTPConnection, caller: AuthenticatedCaller) -> None:
        """Enforce ``caller``'s policy conditions, then its per-tag level; a deny raises :class:`AuthorizationError`.

        Run under the caller's bound execution identity: a stored condition renders as the
        caller's use of it.
        """
        token = caller.user.token
        method = conn.scope.get("method")
        path = caller.canonical_path
        # Resolved once, so both passes read one route.
        try:
            route = resolve_route_meta(caller.routed_path, method)
        except Exception as e:
            logger.exception("access_control: route resolution failed for user %s", token.client_id)
            raise AuthorizationError("Access Denied", principal=token.client_id) from e
        await self._enforce_conditions(path, method, route, token.client_id, token, caller.authorized)
        # A request with no registered route behind it — a method-less scope (websocket), or a path
        # registered nowhere (SPA shell, probe, unmapped) — is governed by the scope layer and the
        # conditions alone. Not an allow-by-omission: every registered ``fenced``/``secret`` route
        # is an HTTP route served on concrete methods, and the boot audit refuses to start unless
        # each resolves back to itself here.
        if method is not None and route is not None:
            await self._enforce_tag_level(
                caller.authorized.standing, path, method, route, token.client_id, caller.authorized.version
            )

    async def _resolve_authorized_policy(self, access_token: AccessToken, user_id: str) -> _AuthorizedPolicy:
        # 2 & 3. The policy version (read ONCE for the whole decision), the principal's standing
        # at it, and the live contexts (fresh). A credential that verifies against a principal the
        # policy store no longer knows (the residue mid-revoke), a disabled principal, an owned
        # key whose owner is gone or disabled, or a credential whose owner claim is not the
        # stored owner is denied here — "authenticated" never means "has no standing". A backend
        # error fails closed as a clean deny, never a raw 500: the decision middleware's
        # on_error handler renders it.
        enforcer = self.enforcer
        try:
            version = await enforcer.current_policy_version()
            standing = await resolve_standing(enforcer, user_id, version=version, verified_claims=access_token.claims)
            contexts = await live_contexts(enforcer, standing)
        except StandingDenied as denied:
            _log_standing_denial(denied)
            raise AuthorizationError("Access Denied", principal=user_id) from denied
        except Exception as e:
            # Log the underlying failure (redis host:port, etc.) server-side, but
            # deny the caller with a generic message that leaks no internal detail.
            logger.exception("access_control: policy/context fetch failed for user %s", user_id)
            raise AuthorizationError("Access Denied", principal=user_id) from e
        return _AuthorizedPolicy(standing=standing, contexts=contexts, version=version)

    async def _enforce_conditions(
        self,
        canonical_path: str,
        method: str | None,
        route: RouteMetadata | None,
        user_id: str,
        access_token,
        authorized: _AuthorizedPolicy,
    ) -> None:
        # 4 & 5. Enforce the key's own condition, then (for an owned key whose owner carries
        # one) the OWNER's as a separate pass over the owner's policy data, scopes and live context. Both read
        # ``.request.path`` as the canonical, root-stripped path every door shares. Two passes
        # are an AND — no jq string concatenation (splicing is injection-shaped).
        standing = authorized.standing
        passes = jq_passes(
            standing,
            user_id=user_id,
            claims=access_token.claims,
            contexts=authorized.contexts,
            scopes=standing.effective_scopes,
            now=time.time(),
        )
        try:
            async with bound_conditions_view(standing):
                for jq_pass in passes:
                    rendered = await render_condition(jq_pass.condition)
                    await self.enforcer.enforce(jq_pass.context_for(method, canonical_path, route), rendered)
        except Exception as e:
            # Log the underlying failure (jq internals, render errors) server-side,
            # but deny the caller with a generic message that leaks no internal detail.
            logger.exception("access_control: policy enforcement failed for user %s", user_id)
            raise AuthorizationError("Access Denied", principal=user_id) from e

    async def _enforce_tag_level(
        self,
        standing: Standing,
        canonical_path: str,
        method: str,
        route: RouteMetadata,
        user_id: str,
        version: int,
    ) -> None:
        # 5b. The per-tag LEVEL pass — Layer 2 of the (resource-x-action) model,
        # INTERSECTED with the base-tier jq above (fail-closed AND). Skipped for an admin
        # governing role; a fenced/secret route is admin-only; a self-service route needs
        # no level; any other grantable route needs the governing role's per-tag level
        # (the OWNER's role for an owned key — keys inherit the owner). An
        # infra fault fails closed as a clean deny.
        try:
            allowed, cause = await role_level_decision_for_route(
                standing.policy, standing.owner_policy, route, method, version
            )
        except Exception as e:
            logger.exception("access_control: per-tag level resolution failed for user %s", user_id)
            raise AuthorizationError("Access Denied", principal=user_id) from e
        if not allowed:
            logger.warning(
                "access_control: per-tag level denied user %s on %s %s (%s)",
                user_id,
                method,
                canonical_path,
                cause.value if cause else "deny",
            )
            raise AuthorizationError("Access Denied", principal=user_id, cause=cause)
