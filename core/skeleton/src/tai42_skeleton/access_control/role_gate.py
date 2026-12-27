"""The per-tag ACCESS-LEVEL gate — Layer 2 of the (resource-x-action) model.

A role's editable grant is a map ``feature-tag → none|read|write``. This module holds
the PURE decision the enforcement gate and the capability projection SHARE (never two
divergent copies): given a request's resolved route (its ``tags`` + ``action``) and a
role's grant map, decide allow/deny and name the CAUSE of any denial. It also resolves
a concrete request ``(path, method)`` to its registered :class:`RouteMetadata` so the
gate can read the route's feature tags and action-class.

The base-tier ceiling (owner-scoping, the ``/api/auth`` control-plane gate, the viewer
read-only ceiling) is a SEPARATE term carried by the seeded jq base and enforced
alongside this one — this module answers ONLY the per-tag level question plus the
admin-only fence, and the enforcement site intersects the two (fail-closed).
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from enum import Enum
from typing import Literal

from tai42_kit.settings import register_settings_reset

from tai42_skeleton.access_control.path_canon import (
    ENCODED_SLASH,
    MalformedPathError,
    canonicalize_path,
    canonicalize_request_path,
    under_prefix,
)
from tai42_skeleton.app.route_registry import (
    GenerationView,
    RouteMetadata,
    RouteRegistry,
    method_to_action,
    route_registry,
)
from tai42_skeleton.middleware.audit_log import UNMATCHED_ROUTE
from tai42_skeleton.routers.paths import AUTH_API_PREFIX

# A role's editable grant map: feature-group TAG name → its access level. An absent tag
# is treated as ``none`` (deny) — the default-deny posture the whole gate rests on.
RoleGrants = dict[str, str]

# The access levels, ranked so a higher level satisfies every lower action: ``write``
# satisfies read+write, ``read`` satisfies read, ``none`` satisfies nothing.
_LEVEL_RANK: dict[str, int] = {"none": 0, "read": 1, "write": 2}
_ACTION_RANK: dict[str, int] = {"read": 1, "write": 2}

# What opens a route for a non-admin role (see :func:`role_reach`).
RoleReach = Literal["level", "self_service", "admin_only", "public"]


class DenialCause(Enum):
    """The internal CAUSE of a per-request denial, attached to the denial for debugging/logging.

    The EXTERNAL response stays a generic 403 (no information leak); only the internal detail/log line
    names the cause.
    """

    HARD_FENCE = "hard-fence"
    LEVEL_MISS = "level-miss"
    SCOPE_MISS = "scope-miss"


def level_satisfies(level: str, action: str) -> bool:
    """Whether a role's ``level`` on a tag satisfies a request's derived ``action``.

    ``write`` satisfies ``read`` and ``write``; ``read`` satisfies ``read``; ``none`` (or an unknown level)
    satisfies nothing. Fail-closed on an unknown level.
    """
    return _LEVEL_RANK.get(level, 0) >= _ACTION_RANK[action]


def grant_map_admits(meta: RouteMetadata, method: str, grants: RoleGrants) -> tuple[bool, DenialCause | None]:
    """The pure per-tag decision for a NON-ADMIN role over a resolved gated route.

    * A ``fenced``/``secret`` route is admin-only — no per-tag level opens it, so it is a
      hard-fence DENY.
    * Otherwise the route is grantable: it is admitted iff ANY of the route's feature
      tags carries a level that satisfies the method's derived action (a role granted a
      tag reaches every grantable route under it). An absent tag is level ``none``.

    Returns ``(allowed, cause)``; ``cause`` is ``None`` on an allow, else the denial
    cause for the caller to log.
    """
    if meta.action in ("fenced", "secret"):
        return False, DenialCause.HARD_FENCE
    derived = method_to_action(method)
    for tag in meta.tags:
        if level_satisfies(grants.get(tag, "none"), derived):
            return True, None
    return False, DenialCause.LEVEL_MISS


def role_reach(meta: RouteMetadata) -> RoleReach:
    """A route's role reach: what opens it for a non-admin role.

    ``public`` when the route is not authenticated (it answers everyone without a login);
    ``level`` when a role's per-tag level opens it; ``self_service`` when every non-admin
    role keeps it without a level (the base-tier jq carves it in from the same
    declaration); ``admin_only`` when a ``fenced``/``secret`` action class reserves it, or
    when it is a control-plane route the base-tier ceiling reserves (a path under the
    ``/api/auth`` prefix the base-tier jq refuses every non-self-service request on).
    """
    if not meta.authed:
        return "public"
    if meta.action in ("fenced", "secret"):
        return "admin_only"
    if meta.self_service:
        return "self_service"
    if under_prefix(canonicalize_path(meta.path), AUTH_API_PREFIX):
        return "admin_only"
    return "level"


# -- concrete (path, method) → registered route resolution -------------------

# A path-template segment (``{name}`` or ``{name:path}``) → its matching sub-pattern: a
# plain segment matches one path segment; a ``:path`` segment matches the rest greedily.
_TEMPLATE_SEGMENT = re.compile(r"\{([^}:]+)(:path)?\}")


def route_template_regex(template: str) -> re.Pattern[str]:
    """The anchored regex a concrete request path matches when it is served by route ``template``.

    A ``{name}`` segment matches one path segment; a ``{name:path}`` segment matches the rest.
    """

    def _sub(match: re.Match[str]) -> str:
        return "(?:.+)" if match.group(2) else "(?:[^/]+)"

    pattern = _TEMPLATE_SEGMENT.sub(lambda m: _sub(m), re.escape(template).replace(r"\{", "{").replace(r"\}", "}"))
    return re.compile(f"^{pattern}$")


def served_methods(meta: RouteMetadata) -> frozenset[str]:
    """The methods the ASGI router actually serves ``meta`` on.

    Starlette adds ``HEAD`` to every ``GET`` route while the registry stores only the
    DECLARED set. The index must key on the SERVED set: a method missing from it resolves
    to no route, skipping the level pass and the admin-only fence.
    """
    declared = frozenset(meta.methods)
    if "GET" not in declared:
        return declared
    return declared | {"HEAD"}


def _index_entry(
    meta: RouteMetadata,
    concrete: dict[tuple[str, str], RouteMetadata],
    templated: list[tuple[re.Pattern[str], frozenset[str], RouteMetadata]],
) -> None:
    """File ``meta`` into the concrete or templated structure under its SERVED methods.

    Key/compile on the CANONICALIZED registered path so the index and the canonicalized
    lookup decide on the identical form — a registered route can never fail to resolve
    through a shape mismatch.
    """
    methods = served_methods(meta)
    canonical = canonicalize_path(meta.path)
    if "{" in canonical:
        templated.append((route_template_regex(canonical), methods, meta))
    else:
        for method in methods:
            concrete[canonical, method] = meta


class RouteIndex:
    """The concrete and templated index of a route set, answering which route a concrete request resolves to.

    The MOUNTED surfaces (MCP transports, the sub-MCP mount) are indexed SEPARATELY from the
    handler routes, so :meth:`resolve_handler` — which feeds the per-tag LEVEL gate — never sees
    a mount (a mount carries no feature tag; level-gating it would deny all protocol traffic).
    :meth:`resolve_served` consults them alongside the handler index so the scope layer can
    recognise a mounted transport as the authenticated surface the registry declares it to be,
    the configured transport paths covered with no hard-coded literal.

    A route ``registry`` holds out of a path (:meth:`RouteRegistry.holds_out`) never resolves there.
    """

    def __init__(self, routes: Iterable[RouteMetadata], registry: RouteRegistry) -> None:
        """Index ``routes``, each held out where ``registry`` holds it out."""
        self._registry = registry
        self._concrete: dict[tuple[str, str], RouteMetadata] = {}
        self._templated: list[tuple[re.Pattern[str], frozenset[str], RouteMetadata]] = []
        self._mounted_concrete: dict[tuple[str, str], RouteMetadata] = {}
        self._mounted_templated: list[tuple[re.Pattern[str], frozenset[str], RouteMetadata]] = []
        for meta in routes:
            if meta.mounted:
                _index_entry(meta, self._mounted_concrete, self._mounted_templated)
            else:
                _index_entry(meta, self._concrete, self._templated)

    def resolve_handler(self, path: str, method: str | None) -> RouteMetadata | None:
        """The handler route a concrete request ``(path, method)`` resolves to, or ``None``.

        The path is canonicalized first so the match decides on the same form the verifier uses;
        a malformed path resolves to ``None``.
        """
        if method is None:
            return None
        try:
            canonical = canonicalize_path(path)
        except MalformedPathError:
            return None
        carries_encoded_slash = ENCODED_SLASH in canonical
        exact = self._concrete.get((canonical, method))
        if exact is not None and self._serves(exact, canonical):
            return _fail_closed_on_encoded_slash(exact, canonical, carries_encoded_slash)
        for pattern, methods, meta in self._templated:
            if method in methods and pattern.fullmatch(canonical) and self._serves(meta, canonical):
                return _fail_closed_on_encoded_slash(meta, canonical, carries_encoded_slash)
        return None

    def resolve_served(self, path: str, method: str | None) -> RouteMetadata | None:
        """The served surface a request ``(path, method)`` reaches — handler OR mount — or ``None``."""
        handler = self.resolve_handler(path, method)
        # A SPECIFIC authenticated handler route is authoritative and wins outright. But the
        # Studio SPA catch-all (``/{spa_path:path}``, ``authed=False`` → ``public``) is a handler
        # route that matches EVERY GET path as the dataless fallback shell, so a bare
        # "handler-wins" would let it SHADOW a mounted transport (``/sse``, the sub-MCP
        # ``/app/{path}``) and keep that transport public at the scope layer. So when the handler
        # match is public (the shell, or any declared-public route), consult the mounted index
        # first: a mount is a specific authenticated surface and must win over the catch-all. The
        # public handler is returned only when no mount claims the path.
        if handler is not None and not handler.public:
            return handler
        if method is None:
            return None
        try:
            canonical = canonicalize_path(path)
        except MalformedPathError:
            return None
        exact = self._mounted_concrete.get((canonical, method))
        if exact is not None and self._serves(exact, canonical):
            return exact
        for pattern, methods, meta in self._mounted_templated:
            if method in methods and pattern.fullmatch(canonical) and self._serves(meta, canonical):
                return meta
        return handler

    def _serves(self, meta: RouteMetadata, canonical: str) -> bool:
        """Whether route ``meta`` serves the canonical path, the registry holding it out of none of it."""
        return not self._registry.holds_out(canonical, control_plane_excluded=meta.control_plane_excluded)


# The index of the committed generation — the routes the epoch serves — rebuilt when the
# registry version moves, so a route a reload attaches resolves the moment its generation
# commits and a route it drops stops resolving then. A mount the serving app records at boot
# lands in the committed generation, so it resolves though the boot audits ran before it.
_served_index: GenerationView[RouteIndex] = GenerationView(
    route_registry, lambda routes: RouteIndex(routes, route_registry)
)


@register_settings_reset
def reset_route_index() -> None:
    """Drop the served route index so the next lookup rebuilds it.

    A commit never needs this call: the index follows the registry version. The drop serves what
    the version does not count — the settings reset (``@register_settings_reset``) and a registry
    whose records were replaced wholesale instead of recorded.
    """
    _served_index.reset()


def resolve_route_meta(path: str, method: str | None) -> RouteMetadata | None:
    """The served :class:`RouteMetadata` a concrete request ``(path, method)`` resolves to, or ``None``.

    ``None`` is returned when the path is not a served handler route.
    ``None`` is NOT an allow: a path with no registered route is not a grantable gated
    route (it is the public SPA shell, an operational probe, or an unmapped path), and
    those are governed by the scope layer + the jq base — the per-tag pass simply does
    not act on them. Every registered ``fenced``/``secret`` route resolves here — the boot
    audit refuses to start otherwise — so the admin-only fence is never skipped through a
    failed resolution; a grantable route carries no such audit.
    A concrete path matching a templated route's pattern resolves to that route's
    metadata (feature tags + action-class). The path is canonicalized first so the match
    decides on the same form the verifier uses; a malformed path resolves to ``None``
    (denied fail-closed by the verifier/middleware, never opened here).
    """
    return _served_index.current().resolve_handler(path, method)


def resolve_served_surface(path: str, method: str | None) -> RouteMetadata | None:
    """The served surface a request ``(path, method)`` reaches — handler OR mount.

    :func:`resolve_route_meta` answers handler routes only (and the per-tag LEVEL gate must keep
    reading only those — a mount carries no tag). The scope layer, by contrast, needs to know
    whether a path is a registered AUTHENTICATED surface at all, including the MCP transports and
    the sub-MCP mount, so that an unmapped-but-registered authed surface resolves to the universal
    scope rather than failing closed. So this falls back to the mounted index when no handler route
    matches. Returns ``None`` for a path the application does not serve (handler or mount), or when
    ``method`` is absent.
    """
    return _served_index.current().resolve_served(path, method)


def _fail_closed_on_encoded_slash(meta: RouteMetadata, canonical: str, carries_encoded_slash: bool) -> RouteMetadata:
    """Return ``meta`` unless the canonical path carries an encoded slash on a non-raw-path-matched route.

    In that case authz would be reasoning on a different form than the router — Starlette matched that route
    on the decoded path, where the encoded slash split the segment — so raise :class:`MalformedPathError`
    (a fail-closed deny the callers turn into a denial), never return the route.
    """
    if carries_encoded_slash and not meta.raw_path_matched:
        raise MalformedPathError(
            f"path {canonical!r} carries an encoded slash but route {meta.path!r} is not raw-path-matched"
        )
    return meta


def declares_any_authenticated(path: str, method: str | None) -> bool:
    """Whether the registered route a request ``(path, method)`` resolves to declares ``any_authenticated``.

    The resource guard and the capability projection read the declaration through this one
    lookup. A path :func:`resolve_route_meta` refuses to reason about (an encoded slash off a
    route that is not raw-path-matched) is not such a route: it falls to resolution, which
    denies it.
    """
    try:
        meta = resolve_route_meta(path, method)
    except MalformedPathError:
        return False
    return meta is not None and meta.any_authenticated


def refusal_route(path: str, method: str | None) -> str:
    """The clean route TEMPLATE for a gate refusal, or ``<unmatched>``.

    A refusal is answered BEFORE (or instead of) routing, so the scope carries no
    route match: resolve the registered template from the registry rather than the
    bare path, which can carry a path-borne secret (``/trigger/{token}``). A path
    with no registered gated route has no template — ``<unmatched>``, as does an
    encoded-slash path fenced off a non-raw route, or a path refused as malformed. Shared by every refusal site (the
    auth-error handler, the resource guard) so one derivation feeds them all.
    """
    try:
        meta = resolve_route_meta(canonicalize_request_path(path), method)
    except MalformedPathError:
        return UNMATCHED_ROUTE
    return meta.path if meta is not None else UNMATCHED_ROUTE
