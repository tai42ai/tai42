"""MCP token-verifier adapter wiring the access-control middleware stack and identity providers."""

import logging
from datetime import UTC, datetime

from fastmcp.server.auth import AccessToken, TokenVerifier
from mcp.server.auth.middleware.auth_context import AuthContextMiddleware
from starlette.middleware import Middleware
from starlette.requests import HTTPConnection
from starlette.responses import JSONResponse
from tai42_contract.access_control.identity import IdentityProvider
from tai42_contract.app import tai42_app

from tai42_skeleton.access_control.backend import (
    AccessControlAuthBackend,
    AuthorizationError,
    CredentialCheckUnavailableError,
    IdentityProviderUnavailableError,
    ReloadInProgressError,
)
from tai42_skeleton.access_control.challenge import McpChallengeMiddleware
from tai42_skeleton.access_control.decision import AccessDecisionMiddleware
from tai42_skeleton.access_control.middleware import PolicyVersionScopeMiddleware, ResourceGuardMiddleware
from tai42_skeleton.access_control.path_canon import MalformedPathError, request_canonical_path
from tai42_skeleton.access_control.principal_lifecycle import SkeletonAccountsAdminServices
from tai42_skeleton.access_control.role_gate import refusal_route
from tai42_skeleton.access_control.settings import AccessControlSettings
from tai42_skeleton.access_control.verifier import AccessControlVerifier
from tai42_skeleton.app.reload_gate import reload_gate
from tai42_skeleton.middleware.audit_log import UNAUTHENTICATED, emit_audit_line
from tai42_skeleton.settings.audit_log import audit_log_settings

logger = logging.getLogger(__name__)


def handle_auth_error(conn: HTTPConnection, exc: Exception) -> JSONResponse:
    """Render an auth-middleware exception as a generic 401/403/503 (or the retriable reload envelope).

    Emits a refusal audit line at the door and never leaks the exception's
    internal detail to the caller.
    """
    # A reload holds the gate and cleared the identity registry (its reset->reimport
    # window): answer the SAME retriable ``reloading`` envelope the dispatch surface
    # uses, so the client retries rather than seeing a spurious 401. A transient infra
    # condition, not an authentication decision — no refusal audit line, no error log.
    if isinstance(exc, ReloadInProgressError):
        return reload_gate.reject_response()

    # Log the full failure server-side (loud), but never surface the exception
    # string to the caller — it can carry internal detail (redis host:port, jq
    # internals). An authenticated-but-denied caller (AuthorizationError) gets a
    # 403; a credential a provider failed on gets a 503, since it may be valid; any other
    # authentication failure gets a 401. Every body is fixed and generic.
    logger.error("Authentication middleware error: %s", exc, exc_info=exc)
    if isinstance(exc, AuthorizationError):
        status, error, principal, cause = 403, "Forbidden", exc.principal, exc.cause
    elif isinstance(exc, CredentialCheckUnavailableError):
        status, error, principal, cause = 503, "Service Unavailable", UNAUTHENTICATED, None
    else:
        status, error, principal, cause = 401, "Unauthorized", UNAUTHENTICATED, None

    # Refusal audit line, emitted AT the refusal site because the accept trail
    # (AuditLogMiddleware) covers only ADMITTED requests. A 403 is authenticated-but-
    # denied: the AuthorizationError carries the caller it refused, and the internal
    # DenialCause, recorded as ``reason=`` when the per-tag pass set it. A 401 or a 503
    # has no authenticated caller — the explicit ``unauthenticated`` marker, never
    # ``anonymous``. Duration is 0: the request is
    # refused at the door, with no downstream work to time. Gated on the same switch
    # and only for http (a websocket carries no method/status), mirroring the accept
    # middleware.
    if audit_log_settings().enable and conn.scope.get("type") == "http":
        try:
            refusal_path = request_canonical_path(conn.scope)
        except MalformedPathError:
            refusal_path = conn.url.path
        emit_audit_line(
            principal,
            conn.scope["method"],
            refusal_route(refusal_path, conn.scope.get("method")),
            status,
            0,
            datetime.now(UTC).isoformat(),
            reason=cause.value if cause else None,
        )

    return JSONResponse({"error": error}, status_code=status)


class AuthAdapter(TokenVerifier):
    """Token verifier that installs the access-control middleware stack and resolves identity providers.

    The stack, outermost first: the MCP sign-in pointer (:class:`McpChallengeMiddleware`), the
    request's policy-version scope, the access decision (credential, identity bind, policy), the
    auth-context helper, and the resource guard.
    """

    def __init__(self, settings: AccessControlSettings):
        """Wire the verifier and middleware stack from ``settings``, deferring provider resolution to first use."""
        super().__init__()
        self.settings = settings

        # Install the application's AccountsAdminServices onto the settings' runtime
        # slot BEFORE any accounts-provider factory receives the object. This is the
        # one place the settings are handed to provider factories, so every downstream
        # factory — the verifier chain, the login aggregator/logout dispatcher, and any
        # accounts-provider factory — reaches these services as ``settings.admin`` (the
        # AccountsProviderSettings Protocol), never by importing the application.
        settings.admin = SkeletonAccountsAdminServices()

        # Provider resolution is DEFERRED, not done here. AuthAdapter is built in
        # build_app(), which runs BEFORE start() imports the manifest's identity
        # plugin modules that register the providers in the module-level registry.
        # An eager registry lookup at construction would therefore raise "unknown
        # provider" on every boot. The verifier resolves the providers through
        # _get_identity_providers on the FIRST verify_token — by then start() has
        # populated the registry — and memoizes them.
        self._internal_verifier = AccessControlVerifier(settings, provider_factories=self._get_identity_providers)

        self._middleware_stack = self._get_access_control_middleware()

    def _get_identity_providers(self) -> list[IdentityProvider]:
        # Resolve EVERY configured provider from the CURRENT epoch's eagerly-instantiated
        # providers (recorded by ``probe_identity_provider`` at build time), preserving
        # the configured order (the verifier tries them in turn) — no per-request
        # re-instantiation on the serving path. With no chain configured the names are the
        # live providers' own, name-sorted: the registry's are those a reload is filling, and
        # the caller remembers what is returned here. No live provider, or a missing name —
        # an epoch whose providers are mid-build, or a genuine misconfiguration — raises the
        # precise ``IdentityProviderUnavailableError`` so the backend answers the retriable
        # ``reloading`` envelope while a build is in flight and fails closed otherwise.
        from tai42_skeleton.app.instance import app

        names = self.settings.auth_providers
        if names is None:
            names = sorted(app._live_serving_core.active_auth_providers)
            if not names:
                raise IdentityProviderUnavailableError("no identity provider is live")
        providers: list[IdentityProvider] = []
        for name in names:
            provider = tai42_app.accounts.active_provider(name)
            if provider is None:
                raise IdentityProviderUnavailableError(f"identity provider {name!r} is not registered")
            providers.append(provider)
        return providers

    def _get_access_control_middleware(self) -> list[Middleware]:
        if not self.settings.enable:
            return []

        return [
            # 1. MCP sign-in pointer (outermost, so every 401 beneath it — this stack's and the
            #    MCP library's inner gate's — passes through it): a 401 from an MCP endpoint
            #    gains the WWW-Authenticate pointer to its protected-resource metadata.
            Middleware(McpChallengeMiddleware),
            # 2. One policy-version read for the whole access-control decision below; the
            #    resource guard closes it as it hands the request to the app.
            Middleware(PolicyVersionScopeMiddleware),
            # 3. Identity & Policy (Reads cached Redis data): the credential, the caller's
            #    identity bound, then its policy decided under that bind, which spans the route.
            Middleware(
                AccessDecisionMiddleware,
                backend=AccessControlAuthBackend(self._internal_verifier, self.settings),
                on_error=handle_auth_error,  # Renders denials as generic 401/403, hiding internal detail
            ),
            # 4. Context Helper (Populates request.user / request.auth)
            Middleware(AuthContextMiddleware),
            # 5. Route Authorization (Resource Guard)
            Middleware(
                ResourceGuardMiddleware,
                verifier=self._internal_verifier,
                public_resource_id=self.settings.public_resource_id,
            ),
        ]

    async def verify_token(self, token: str) -> AccessToken | None:
        """Verify ``token`` through the internal verifier, returning the access token or ``None``."""
        return await self._internal_verifier.verify_token(token)

    def get_middleware(self) -> list[Middleware]:
        """Return the access-control middleware stack this adapter installs."""
        return self._middleware_stack
