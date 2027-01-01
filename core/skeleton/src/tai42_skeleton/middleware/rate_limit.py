"""App-level rate limiter for every PUBLIC route.

Coverage is DERIVED, never listed: a route declares whether it is public
(``authed=False``) and the route registry records that, so this middleware reads
the registry and throttles every unauthenticated route it finds. A new public route
— a plugin's inbound webhook, a new login route — is flood-limited the moment it
registers, with nothing to remember to add here. Authed routes pass straight
through: the credential is the gate there. So do the two health checks
(:data:`_HEALTH_PATHS`): they report on the process and its stores, so neither may
depend on the counter store.

Each request is matched against the registered surface and answered by the MOST
SPECIFIC route that covers it (longest static path prefix first, so a concrete
route always beats the Studio SPA catch-all). A request whose best match is authed,
or that matches no registered route at all, is not the limiter's business. A surface
that answers requests no registered route describes charges them itself, to the family
it names (:func:`charge_family`).

Routes are grouped into FAMILIES so their counters stay disjoint and a flood on one
public route cannot exhaust another's budget. A family is the route's path stem
(:func:`family_of`): ``/trigger/{token}`` and ``/universal_webhook/{topic}`` are
their own families, the six ``/api/channels/web/*`` routes share one. A family's name
is lower-case, as the operator's overrides are keyed. A route may
name its family and its family's default budget itself
(``DeclaredRouteMetadata.rate_limit_family`` / ``rate_limit_budget``); every public
route of one family declares the same budget (:func:`family_budgets`). A family
whose routes declare none is charged the ``TAI_RATE_LIMIT_DEFAULT_*`` budget, and
an operator override tunes any family field by field (see
:mod:`tai42_skeleton.settings.rate_limit`), so a budget tunes a route, it never
decides whether the route is covered.

Keying and window semantics: a fixed-window Redis counter per client bucket,
INCR + EXPIRE issued in one pipeline (a pipeline cannot branch on INCR's result;
re-setting the TTL every hit is harmless), key TTL = 2x the window. The client
bucket comes from the shared resolver (:mod:`tai42_kit.utils.client_address`), which
believes ``X-Forwarded-For`` only under a declared proxy-trust statement and
collapses an IPv6 client to its /64.

This layer bounds REQUESTS per family. What a request then buys is the route's own
business: a channel whose routes mint conversation addresses charges a per-client
budget of its own beneath this one.

The app registers this middleware at construction, so the public surface is
rate-limited by default — a public route is exposed by design and must not ship
without its flood control.
"""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final

from redis.asyncio import Redis as AsyncRedis
from starlette.requests import HTTPConnection
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send
from tai42_contract.app import RateLimitBudget
from tai42_contract.errors import CallerFacingError, ErrorKind
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.redis import RedisClient
from tai42_kit.utils.client_address import (
    XFF_HEADER,
    ClientTrustSettings,
    client_bucket,
    warn_if_proxy_trust_undeclared,
)

from tai42_skeleton.app.route_registry.generation_view import GenerationView
from tai42_skeleton.app.route_registry.metadata import RouteMetadata
from tai42_skeleton.app.route_registry.registry import route_registry
from tai42_skeleton.app.route_registry.route_matchers import RouteMatcher, RouteMatcherTable
from tai42_skeleton.middleware.audit_log import UNAUTHENTICATED, UNMATCHED_ROUTE, emit_audit_line
from tai42_skeleton.routers.paths import HEALTH_PATH, READY_PATH
from tai42_skeleton.settings.audit_log import audit_log_settings
from tai42_skeleton.settings.rate_limit import RateLimitSettings, rate_limit_settings

logger = logging.getLogger(__name__)

# The budget the skeleton's own single-request public routes declare: one request buys real
# work (a webhook fan-out, a ticket redemption, a tool run per trigger), so they are held
# tighter than the app-wide default.
SKELETON_ROUTE_BUDGET: Final = RateLimitBudget(limit=60, burst=10)

# How many leading STATIC path segments name a route family. Two is what keeps the
# families a deployment actually runs disjoint without splitting the routes of one
# surface: ``/api/channels/web/*`` (page, assets, messages, stream, answer, rotate)
# folds into ``channels_web``, while ``/api/channels/slack/inbound`` stays its own
# family rather than sharing that budget.
_FAMILY_SEGMENTS = 2

# The liveness and readiness probes: answered whatever the state of the counter store, and never counted.
_HEALTH_PATHS = frozenset({HEALTH_PATH, READY_PATH})

# Stripped before the family stem is read: it names the transport namespace every
# ``/api`` route shares, so keeping it would spend a segment saying nothing.
_API_SEGMENT = "api"

# The family of a route whose path is parameterised from its first segment — the
# Studio SPA catch-all ``/{spa_path:path}``, which serves the shell and its assets.
_ROOT_FAMILY = "root"

# Once-per-process guard for the rate-limiting-OFF warning: the startup summary
# fires it at most once even across in-place reloads (each reload re-runs the
# summary), so a Redis-less deployment logs the warning a single time.
_RATE_LIMIT_OFF_WARNED = False

# The operator-facing warning emitted once when no Redis backs the rate limiter at
# startup-summary time — every public route is then unthrottled.
_RATE_LIMIT_OFF_WARNING = (
    "rate limiting: OFF — no Redis configured (TAI_RATE_LIMIT_REDIS_URL or TAI_DEFAULT_REDIS_URL), so EVERY "
    "public route (registered authed=False, whatever registered it) passes through UNTHROTTLED. "
    "Set TAI_RATE_LIMIT_REDIS_URL to enable flood control."
)


def warn_if_rate_limiting_off(log: logging.Logger) -> None:
    """Validate the trusted-proxy roster and report the limiter's boot posture.

    Constructing ``ClientTrustSettings`` first — before any dedup guard — runs its
    roster validator on every call, so a malformed ``TAI_RATE_LIMIT_TRUSTED_PROXIES``
    is refused at every boot/reload, Redis-less deployments included. When no Redis
    backs the limiter, emits the once-per-process rate-limiting-OFF warning (every
    public route then passes through); otherwise states the proxy-trust posture. The OFF
    warning is a no-op after its first firing and when Redis IS configured, so a
    Redis-less deployment warns exactly once across boots/reloads and a configured
    deployment never warns. WARNING, not a boot refusal — public routes merely go
    unthrottled.
    """
    global _RATE_LIMIT_OFF_WARNED
    # Read both fresh (not the cached singletons) so they reflect the live env at this
    # boot/reload, and before the once-per-process OFF guard so the roster validator
    # fires on every call: constructing ``ClientTrustSettings`` runs its roster validator — a
    # malformed roster is refused at every boot, Redis-less deployments included.
    settings = RateLimitSettings()
    trust = ClientTrustSettings()
    if not settings.redis.redis_url:
        if not _RATE_LIMIT_OFF_WARNED:
            _RATE_LIMIT_OFF_WARNED = True
            log.warning(_RATE_LIMIT_OFF_WARNING)
        return
    warn_if_proxy_trust_undeclared(log, trust.trusted_proxies, trust.trusted_hops)


def family_of(path: str) -> str:
    """The rate-limit family a route path belongs to: its leading STATIC path segments.

    At most :data:`_FAMILY_SEGMENTS` segments, stopping at the first ``{parameter}``, with
    the shared ``/api`` namespace segment dropped and the rest joined by ``_``, in lower case.

    ``/trigger/{token}`` → ``trigger``; ``/universal_webhook/{topic}`` →
    ``universal_webhook``; ``/api/interactions/callback/{ticket}`` →
    ``interactions_callback``; every ``/api/channels/web/*`` route → ``channels_web``.
    A path parameterised from its first segment has no stem and folds into
    :data:`_ROOT_FAMILY`.
    """
    segments = [segment for segment in path.split("/") if segment]
    if segments and segments[0] == _API_SEGMENT:
        segments = segments[1:]
    stem: list[str] = []
    for segment in segments:
        if segment.startswith("{"):
            break
        stem.append(segment)
        if len(stem) == _FAMILY_SEGMENTS:
            break
    return "_".join(stem).lower() if stem else _ROOT_FAMILY


def _route_family(meta: RouteMetadata) -> str:
    """The family a registered route is charged to: the one it declares, else its path's, in lower case.

    A route declares one for a cost class its path-siblings do not share, e.g. an upload route
    under ``/api/channels/web/*``: a three-segment family is not path-derivable.
    """
    return meta.rate_limit_family.lower() if meta.rate_limit_family else family_of(meta.path)


@dataclass(frozen=True)
class _RouteLimitSpec:
    """What the limiter needs about a matched route.

    Whether it is public, and — when it is — which family's budget it charges.
    """

    authed: bool
    family: str


def _project_family(meta: RouteMetadata) -> _RouteLimitSpec:
    """Project every registered route into its family spec.

    Both authed and public routes are projected: an authed route must be able to out-match
    the public catch-all that also covers its path, or the limiter would throttle it.
    """
    return _RouteLimitSpec(authed=meta.authed, family=_route_family(meta))


class RateLimitFamilyConflictError(RuntimeError, CallerFacingError):
    """Two public routes of one rate-limit family declare different budgets."""

    __tai_error_kind__ = ErrorKind.CONFLICT


def family_budgets(routes: Iterable[RouteMetadata]) -> dict[str, RateLimitBudget | None]:
    """Each rate-limit family's declared budget, over the PUBLIC routes of ``routes``.

    An authed route is never charged (the limiter passes it through), so it takes no part.
    Every public route of one family must carry the same ``rate_limit_budget``, ``None``
    counted as a value — a route that forgets to declare in a declaring family is a
    conflict, never a silently cheaper route. Raises :class:`RateLimitFamilyConflictError`
    naming every route of a disagreeing family.
    """
    declared: dict[str, dict[str, RateLimitBudget | None]] = {}
    for meta in routes:
        if meta.authed:
            continue
        declared.setdefault(_route_family(meta), {})[f"{'/'.join(meta.methods)} {meta.path}"] = meta.rate_limit_budget
    budgets: dict[str, RateLimitBudget | None] = {}
    for family, by_route in declared.items():
        values = set(by_route.values())
        if len(values) > 1:
            raise RateLimitFamilyConflictError(
                f"rate-limit family {family!r}: routes declare different budgets: "
                + "; ".join(f"{route} {budget}" for route, budget in sorted(by_route.items()))
            )
        budgets[family] = values.pop()
    return budgets


def check_rate_limit_families() -> None:
    """Refuse a generation whose public routes disagree on a family budget.

    Reads the generation being built (the staged one during a reload, the committed one at
    boot), so a conflicting reload fails before the swap and the previous epoch keeps serving.
    """
    family_budgets(route_registry.pending_routes())


# The family budgets of the committed generation, rebuilt when the registry version moves.
_family_budgets_view: GenerationView[dict[str, RateLimitBudget | None]] = GenerationView(route_registry, family_budgets)


# The compiled route-matcher table of the committed route generation: a reload commits a new
# generation and bumps the registry version, so the next request rebuilds from the routes the
# epoch serves.
_route_matchers_obj: RouteMatcherTable[_RouteLimitSpec] = RouteMatcherTable(_project_family, route_registry)


def _matcher_for(scope: Scope) -> RouteMatcher[_RouteLimitSpec] | None:
    """The registered route that answers this request, or ``None`` when none matches.

    ``None`` when the registered surface holds none (an unrouted path, or one served by a
    mounted app the registry does not describe — neither is a declared public route).
    """
    return _route_matchers_obj.matcher_for(scope)


def _reset_route_matchers_cache() -> None:
    """Drop the matcher table and the family budgets so the next request rebuilds both.

    Production invalidation rides the registry version; this is for a test that swaps the
    route surface underneath the middleware without recording into the live registry.
    """
    _route_matchers_obj.reset()
    _family_budgets_view.reset()


async def _retry_after(r: AsyncRedis, prefix: str, family: str, bucket: str, limit: int, burst: int) -> int | None:
    """Fixed-window Redis limiter.

    Returns the ``Retry-After`` seconds when either window is over its limit, else
    ``None``. INCR + EXPIRE are one pipeline with EXPIRE issued UNCONDITIONALLY (a pipeline
    cannot branch on INCR's result; re-setting the TTL every hit is harmless). Key TTL =
    2x the window. The ``family`` segment keeps the public route families' counters
    disjoint.
    """
    now = time.time()
    unix_minute = int(now // 60)
    unix_10s = int(now // 10)
    m_key = f"{prefix}rl:{family}:m:{bucket}:{unix_minute}"
    s_key = f"{prefix}rl:{family}:s:{bucket}:{unix_10s}"

    pipe = r.pipeline()
    pipe.incr(m_key)
    pipe.expire(m_key, 120)
    pipe.incr(s_key)
    pipe.expire(s_key, 20)
    results = await pipe.execute()
    m_count, s_count = int(results[0]), int(results[2])

    if m_count > limit:
        return max(1, math.ceil((unix_minute + 1) * 60 - now))
    if s_count > burst:
        return max(1, math.ceil((unix_10s + 1) * 10 - now))
    return None


def _settings_with_counters() -> RateLimitSettings | None:
    """The rate-limit settings, or ``None`` when no Redis is configured and rate limiting is OFF.

    The counters then have nowhere to live, so every request flows straight through. The
    once-per-process boot WARNING is where an operator learns the public routes are
    unthrottled — never a boot refusal.
    """
    settings = rate_limit_settings()
    return settings if settings.redis.redis_url else None


async def _refusal(scope: Scope) -> JSONResponse | None:
    """The 429 response for an HTTP request over its route's budget, else ``None``.

    Reads the rate-limit settings in this call only: the caller runs the downstream app
    after it returns, so a request never keeps a settings instance alive across a config
    reload that retires it.
    """
    settings = _settings_with_counters()
    if settings is None:
        return None
    matcher = _matcher_for(scope)
    # An authed route is gated by its credential; an unrecognised path declares no
    # public route. Neither is this limiter's business.
    if matcher is None or matcher.payload.authed:
        return None
    if matcher.template in _HEALTH_PATHS:
        return None
    return await _charge(scope, settings, family=matcher.payload.family, route=matcher.template)


async def charge_family(scope: Scope, family: str) -> JSONResponse | None:
    """Charge an HTTP request that no registered route answers to ``family``, named in lower case.

    The 429 response when the client is over the family's budget, else ``None``.
    """
    settings = _settings_with_counters()
    if settings is None:
        return None
    return await _charge(scope, settings, family=family, route=UNMATCHED_ROUTE)


async def _charge(scope: Scope, settings: RateLimitSettings, *, family: str, route: str) -> JSONResponse | None:
    """Count the request against its client's budget of ``family``: the 429 response when it is over, else ``None``.

    ``route`` is what the refusal's audit line names.
    """
    budget = settings.budget_for(family, declared=_family_budgets_view.current().get(family))
    # A disabled family means pass through, not block: an off switch opens the
    # family it names, it never closes it.
    if not budget.enabled:
        return None

    conn = HTTPConnection(scope)
    bucket = client_bucket(conn.client.host if conn.client else None, conn.headers.getlist(XFF_HEADER))
    async with client_ctx(RedisClient, settings.redis) as r:
        retry_after = await _retry_after(r, settings.key_prefix, family, bucket, budget.limit, budget.burst)
    if retry_after is None:
        return None
    # Refusal audit at the app's outer edge: the limiter rejects BEFORE the gate, so
    # the caller is unauthenticated. The matched route's TEMPLATE, or that none matched,
    # is the whole of what the line may state — a path-borne token rides in a parameter
    # and is never recorded. Duration is 0: rejected at the edge. Gated on the
    # same audit switch.
    if audit_log_settings().enable:
        emit_audit_line(
            UNAUTHENTICATED,
            scope["method"],
            route,
            429,
            0,
            datetime.now(UTC).isoformat(),
        )
    return JSONResponse(
        {"error": "rate limit exceeded"},
        status_code=429,
        headers={"Retry-After": str(retry_after), "Cache-Control": "no-store"},
    )


class RateLimitMiddleware:
    """Rate-limits every public route; passes everything else through."""

    def __init__(self, app: ASGIApp) -> None:
        """Wrap the downstream ASGI ``app`` this middleware rate-limits."""
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Answer 429 when the request matches an enabled public route over its budget, else pass it through."""
        if scope["type"] == "http":
            response = await _refusal(scope)
            if response is not None:
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)
