"""The process route registry.

Records and matches routes, stages the route generation the epoch serves, rolls back an owner, and audits epoch
route preservation.
"""

from __future__ import annotations

import inspect
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace

from pydantic import BaseModel
from tai42_contract.app import DeclaredRouteMetadata, RateLimitBudget
from tai42_contract.doors import UndeclaredDoorError
from tai42_kit.doors import lookup_door_staged
from tai42_kit.registry import StagedGeneration

from tai42_skeleton.access_control.path_canon import canonicalize_path, under_prefix
from tai42_skeleton.app.route_registry.metadata import (
    CORE_OWNER,
    CrossOwnerRouteCollisionError,
    EpochRouteAuditError,
    RouteDoorError,
    RouteMetadata,
    RouteOwner,
    _ShapeEntry,
)
from tai42_skeleton.app.route_registry.route_action import (
    JSON_MEDIA_TYPE,
    Handler,
    RouteAction,
    _resolve_route_action,
    _shape_specificity,
    derive_route_action,
)
from tai42_skeleton.app.route_shapes import collision, is_fallback_shape, overlap, parse_concrete, parse_shape

RouteKey = tuple[str, tuple[str, ...]]


@dataclass
class _RouteGeneration:
    """The routes one epoch serves: every served row, its ownership shape index and its control-plane transport.

    ``served`` holds every route the generation serves — handler routes, the fallback catch-all and the
    mounted surfaces — keyed as the dedup map keys them; ``shapes`` the handler routes that own a shape;
    ``control_plane_mount`` the canonical path of the streamable-http transport the generation mounted.
    """

    served: dict[RouteKey, RouteMetadata] = field(default_factory=dict[RouteKey, RouteMetadata])
    shapes: list[_ShapeEntry] = field(default_factory=list[_ShapeEntry])
    control_plane_mount: str | None = None


class RouteRegistry:
    """The process's routes, in two records.

    The DEDUP MAP (``_routes``, keyed by ``(path, methods)``) holds every route the process ever
    recorded: recording the same key twice replaces the entry, and it is never rolled back. It is
    the enumeration universe — the offline route listing, the OpenAPI emitter, the parity gate
    and the catalogs read it through :meth:`routes`.

    The STAGED GENERATION holds the routes one epoch serves (:class:`_RouteGeneration`): every
    served row, the ownership shape index (the cross-owner collision check at registration and
    the concrete-path :meth:`match`) and the control-plane transport. An epoch build records into
    a staged generation and commits it atomically with the other per-generation registries, so a
    route whose module stops re-registering, or a transport a reload stops mounting, leaves it
    the instant the build commits. Every served-now reader — the per-request matcher tables, the
    access-control route index, the MCP endpoint table, the control-plane prefixes — reads the
    committed generation (:meth:`live_routes`).
    """

    def __init__(self) -> None:
        """Initialize the empty route map, route generation, and owner-to-modules association."""
        self._routes: dict[RouteKey, RouteMetadata] = {}
        self._version = 0
        self._generation: StagedGeneration[_RouteGeneration] = StagedGeneration(_RouteGeneration)
        # Per plugin owner, the import module(s) whose ``@custom_route`` registered its
        # routes — the module the handler is DEFINED in, which is the module whose
        # import fires the decorator. A plugin whose routes register in a SIBLING of its
        # manifest leaf (the leaf imports the sibling for the side-effect) records the
        # sibling here, so a reload can pop+reimport exactly that sibling under the
        # owner's binding and re-fire its decorators instead of leaving it cached.
        # Process-spine like ``_routes`` (never epoch-staged), so a reload reads the
        # association the live epoch registered.
        self._owner_route_modules: dict[RouteOwner, set[str]] = {}

    @property
    def version(self) -> int:
        """The registry version, bumped by every record and every committed generation flip.

        A table derived from the committed generation (the matcher tables, the access-control route index,
        the MCP endpoint table, the rate limiter's family budgets) memoizes against it and rebuilds from the
        committed generation when it moves. A re-import that records the SAME metadata still bumps it — a
        rebuild is idempotent, a stale table is not.
        """
        return self._version

    def record(
        self,
        *,
        path: str,
        methods: list[str],
        name: str | None,
        door: str,
        handler: Handler,
        summary: str,
        tags: list[str],
        authed: bool,
        request_model: type[BaseModel] | None,
        response_model: type[BaseModel] | None,
        query_model: type[BaseModel] | None = None,
        destructive: bool = False,
        action: RouteAction | None = None,
        self_service: bool = False,
        any_authenticated: bool = False,
        pre_auth: bool = False,
        declared: DeclaredRouteMetadata | None = None,
        owner: RouteOwner = CORE_OWNER,
        public: bool = False,
        no_body_reason: str | None = None,
        enveloped: bool = True,
        success_media_types: Mapping[str, tuple[str, ...]] | None = None,
        mount_base: str | None = None,
    ) -> None:
        """Record one route's metadata.

        A route in the ``/api/*`` spec surface supplies ``declared`` — the
        operation adapter passes an operation's metadata, and a native handler
        passes its own — so its behavioral properties come from a declaration,
        never a divination. A handler that declares nothing (a route outside the
        spec surface) records trivial defaults, since its behavioral metadata is
        never emitted. The per-method success media types are the route's own
        ``success_media_types`` declaration; a method it leaves out answers JSON.
        Raises loudly on a missing minimum-bar field so a route that fails to
        self-describe is caught at import, not in the gate. ``door`` must name a door the
        generation under construction holds, and a ``caller`` door takes only authenticated
        routes, a ``public`` door only public ones (:class:`RouteDoorError`).
        """
        if not summary:
            raise ValueError(f"route {'/'.join(methods)} {path} is missing a non-empty summary")
        if not tags:
            raise ValueError(f"route {'/'.join(methods)} {path} is missing at least one tag")
        if response_model is None:
            if not enveloped:
                raise ValueError(
                    f"route {'/'.join(methods)} {path} declares enveloped=False but no response_model — "
                    "a raw non-enveloped body still needs a real response_model to describe its schema"
                )
            if not (no_body_reason and no_body_reason.strip()):
                raise ValueError(
                    f"route {'/'.join(methods)} {path} declares no response_model and no no_body_reason — "
                    "declare a response model, or pass a non-blank no_body_reason for a route with no JSON body"
                )
        elif no_body_reason is not None:
            raise ValueError(
                f"route {'/'.join(methods)} {path} passes both a response_model and a no_body_reason — "
                "a route has a typed body OR is declared no-body, never both"
            )
        method_key = tuple(sorted(m.upper() for m in methods))
        _check_route_door(door, path, method_key, authed=authed)
        resolved_action = _resolve_route_action(action, method_key, path, authed)
        resolved_media_types = _resolve_success_media_types(path, method_key, success_media_types, enveloped=enveloped)
        behaviour = _route_behaviour(path, declared)
        meta = RouteMetadata(
            path=path,
            methods=method_key,
            name=name or handler.__name__,
            summary=summary,
            description=inspect.cleandoc(handler.__doc__ or ""),
            tags=tuple(tags),
            authed=authed,
            request_model=request_model,
            response_model=response_model,
            query_model=query_model,
            reload_gated=behaviour.reload_gated,
            holds_writer_exit=behaviour.holds_writer_exit,
            answers_leaving=behaviour.answers_leaving,
            answers_completion_owed=behaviour.answers_completion_owed,
            reads_body=behaviour.reads_body,
            error_statuses=behaviour.error_statuses,
            success_status=behaviour.success_status,
            additional_success_statuses=behaviour.additional_success_statuses,
            success_media_types=resolved_media_types,
            action=resolved_action,
            door=door,
            destructive=destructive,
            self_service=self_service,
            any_authenticated=any_authenticated,
            pre_auth=pre_auth,
            owner=owner,
            mount_base=mount_base,
            public=public,
            no_body_reason=no_body_reason,
            enveloped=enveloped,
            max_body_bytes=behaviour.max_body_bytes,
            max_body_refusal=behaviour.max_body_refusal,
            request_media_types=behaviour.request_media_types,
            rate_limit_family=behaviour.rate_limit_family,
            rate_limit_budget=behaviour.rate_limit_budget,
        )
        self._record_shape(meta, method_key)
        self._routes[path, method_key] = meta
        self._generation.write_target().served[path, method_key] = meta
        if owner.kind == "plugin":
            # Remember which import module registered this plugin route, keyed on the
            # owner a reload resolves from its mount binding, so the reload re-fires the
            # right module even when it is a sibling of the manifest leaf. Attribution
            # assumes the handler is DEFINED in the module whose import registers it: a
            # route registered from a module that does not define its handler is not
            # re-fired on reload and the epoch-build audit fails the reload loudly.
            self._owner_route_modules.setdefault(owner, set()).add(handler.__module__)
        self._version += 1

    def record_mounted(
        self, *, path: str, methods: list[str], name: str, door: str, summary: str, control_plane: bool = False
    ) -> None:
        """Record one path TEMPLATE served by a mounted ASGI app — an MCP transport route or the sub-MCP mount.

        Recorded as it is mounted, so the registry describes the whole served surface instead of leaving these
        paths to whichever handler route happens to also match them (the Studio SPA catch-all matches every GET).

        Always ``authed=True``: a mount serves protocol traffic behind its own credential
        gate, never a declared public route, so the flood limiter passes it through
        untouched rather than charging it to the public catch-all's family. It carries no
        feature tags, no models and no declared OpenAPI metadata — it self-describes
        nothing — and its ``mounted`` flag keeps it out of the handler-surface consumers
        (the per-tag role gate, the SPA-shell reserved derivation and its boot audit, the
        route listing the Roles page joins). The action-class is derived from the methods
        for completeness; no gate enforces it.

        A mounted record states what is mounted NOW, so re-mounting (every epoch rebuilds
        the serving app) replaces EVERY mounted record for the path — keyed on the path
        alone, unlike a handler registration — and bumps the version. Keying it on the
        method set as well would accumulate: an epoch that mounts a narrower set would
        leave the previous epoch's wider record standing beside the new one, still
        claiming methods this deployment no longer serves.

        The record lands in the dedup map and in the generation under construction alike.

        ``control_plane=True`` marks the mount as the generation's control-plane transport: its
        canonical path joins :meth:`control_plane_prefixes` once the generation commits.
        ``door`` is the mounted surface's door, held to the same rule as :meth:`record`'s.
        """
        method_key = tuple(sorted(m.upper() for m in methods))
        _check_route_door(door, path, method_key, authed=True)
        meta = RouteMetadata(
            path=path,
            methods=method_key,
            name=name,
            summary=summary,
            description="",
            tags=(),
            authed=True,
            request_model=None,
            response_model=None,
            reload_gated=False,
            holds_writer_exit=False,
            answers_leaving=False,
            reads_body=False,
            error_statuses=(),
            success_status=200,
            additional_success_statuses=(),
            success_media_types={},
            action=derive_route_action(method_key),
            door=door,
            mounted=True,
        )
        target = self._generation.write_target()
        for rows in (self._routes, target.served):
            _replace_mounted(rows, path, method_key, meta)
        if control_plane:
            target.control_plane_mount = canonicalize_path(path)
        self._version += 1

    def control_plane_prefixes(self) -> tuple[str, ...]:
        """The path prefixes of the control plane: ``/api`` plus the mounted streamable-http transport.

        The transport's path is the one the committed generation mounted (``/mcp`` by default,
        the configured path otherwise); before any is mounted, or on an SSE-only transport,
        the set is ``/api`` alone. The sub-MCP mount and the SSE paths are not in it: they are
        mounted surfaces the declared-protection tier resolves. The SPA shell never answers
        under these prefixes.
        """
        mount = self._generation.committed().control_plane_mount
        return ("/api",) if mount is None else ("/api", mount)

    def under_control_plane(self, path: str) -> bool:
        """Whether the router-relative ``path`` lies under one of :meth:`control_plane_prefixes`."""
        return any(under_prefix(path, prefix) for prefix in self.control_plane_prefixes())

    def holds_out(self, path: str, *, control_plane_excluded: bool) -> bool:
        """Whether a route is held out of the router-relative ``path``, as its serving router holds it.

        ``control_plane_excluded`` is the route's flag (:meth:`mark_control_plane_excluded`): such a
        route is held out of every path under the control plane, and any other route of none.
        """
        return control_plane_excluded and self.under_control_plane(path)

    def mark_raw_path_matched(self, path_prefix: str) -> None:
        """Mark every recorded route whose template starts with ``path_prefix`` as raw-path-matched.

        So the access-control resolver knows these routes — and ONLY these — may resolve a request whose
        canonical path carries an encoded slash.

        Called by ``HttpSurface.use_raw_path_key`` alongside the served-router upgrade, so
        the authz metadata and the serving router are marked at the SAME seam and can never
        diverge. Idempotent, and re-applied every epoch (a reload re-imports the routers
        and re-calls ``use_raw_path_key``), so a route re-registered by a reload is re-marked.
        """
        self._mark(lambda meta: meta.path.startswith(path_prefix), raw_path_matched=True)

    def mark_control_plane_excluded(self, path: str) -> None:
        """Mark the recorded route at ``path`` as held out of the control-plane path spaces.

        Called by ``HttpSurface.use_spa_fallback_route`` beside the served route's upgrade to a
        ``SpaFallbackRoute``, so every table attributing a request to a route excludes the
        control plane exactly where the serving router does. Idempotent, re-applied every epoch.
        """
        self._mark(lambda meta: meta.path == path, control_plane_excluded=True)

    def _mark(self, chosen: Callable[[RouteMetadata], bool], **flags: bool) -> None:
        """Replace every chosen row with ``flags`` set, one replaced row per key.

        In the dedup map and the generation under construction's served rows and shape index alike.
        """
        target = self._generation.write_target()
        marked: dict[RouteKey, RouteMetadata] = {}
        for rows in (self._routes, target.served):
            for key, meta in list(rows.items()):
                if chosen(meta):
                    rows[key] = marked.setdefault(key, replace(meta, **flags))
        target.shapes[:] = [
            replace(entry, meta=marked[entry.meta.path, entry.meta.methods])
            if (entry.meta.path, entry.meta.methods) in marked
            else entry
            for entry in target.shapes
        ]
        self._version += 1

    def routes(self) -> list[RouteMetadata]:
        """Every recorded route, ordered by path then methods for a stable spec."""
        return [self._routes[key] for key in sorted(self._routes)]

    # -- shape index (cross-owner collision + concrete-path ownership) ----------

    @staticmethod
    def _served_methods(method_key: tuple[str, ...]) -> frozenset[str]:
        """The methods a route is served on — ``GET`` implies ``HEAD`` (Starlette adds it).

        So a public GET route answers HEAD probes on the same tier.
        """
        declared = frozenset(method_key)
        return declared | {"HEAD"} if "GET" in declared else declared

    def _shape_target(self) -> list[_ShapeEntry]:
        """The write-target shape list: the staged generation's during an epoch build, else the committed one's.

        Cold boot writes committed directly.
        """
        return self._generation.write_target().shapes

    def _record_shape(self, meta: RouteMetadata, method_key: tuple[str, ...]) -> None:
        """Index one handler route by shape, raising on a cross-owner collision.

        Every handler route of any path shape is indexed so the ownership :meth:`match` answers
        for it. Two kinds stay out: a MOUNTED surface (served behind the mount's own credential
        gate, not a handler), and a BARE REST-CONVERTER fallback (``/{name:path}`` — see
        :func:`is_fallback_shape`), which claims no path of its own and is governed by the
        gate's fallback tier instead.
        """
        shape = parse_shape(meta.path)
        if meta.mounted or is_fallback_shape(shape):
            return
        served = self._served_methods(method_key)
        target = self._shape_target()
        for entry in target:
            if entry.meta.owner != meta.owner and collision(shape, served, entry.shape, entry.methods):
                raise CrossOwnerRouteCollisionError(
                    f"route {'/'.join(method_key)} {meta.path} (owner {meta.owner}) collides with "
                    f"{'/'.join(sorted(entry.methods))} {entry.meta.path} (owner {entry.meta.owner}) — "
                    "one owner per route shape; remap the mount base to resolve"
                )
        target[:] = [e for e in target if not (e.meta.path == meta.path and e.methods == served)]
        target.append(_ShapeEntry(shape=shape, methods=served, meta=meta))

    def api_shape_index(self) -> list[_ShapeEntry]:
        """The committed shape generation — each entry's parsed shape, served methods, and owning metadata.

        Covers EVERY indexed handler route, not just the ``/api`` surface the name records: a
        non-``/api`` core route rides the same generation. The marketplace install pre-flight and
        preview door read it to collision-check a candidate ``/api`` route against exactly the
        ownership the live epoch serves (unlike :meth:`routes`, whose dedup map keeps an
        uninstalled plugin's stale entry); a candidate ``/api`` shape can only overlap another
        ``/api`` shape, so the non-``/api`` entries present here never collide with one.
        """
        return list(self._generation.committed().shapes)

    def live_routes(self) -> list[RouteMetadata]:
        """Every route the committed generation serves, in path then methods order.

        Its handler routes, the fallback catch-all and the mounted surfaces.
        """
        served = self._generation.committed().served
        return [served[key] for key in sorted(served)]

    def pending_routes(self) -> list[RouteMetadata]:
        """Every route of the generation being built, in path then methods order.

        The staged one during an epoch build, else the committed one.
        """
        served = self._generation.write_target().served
        return [served[key] for key in sorted(served)]

    def match(self, path: str, method: str) -> RouteMetadata | None:
        """The registered handler route that OWNS the concrete request ``(path, method)``, or ``None``.

        Deterministic: cross-owner shapes never overlap, so at most one owner matches; among a single
        owner's overlapping shapes the most specific (most literal segments) wins.
        """
        concrete = parse_concrete(path)
        best: _ShapeEntry | None = None
        for entry in self._generation.committed().shapes:
            if method not in entry.methods or not overlap(concrete, entry.shape):
                continue
            # Strict ``>`` keeps the FIRST-registered entry on an equal-specificity,
            # same-owner, same-method overlap, and this MUST equal Starlette's first-match:
            # the declared-public tier reads this match, so the authed route of such an
            # overlap must be registered before the public one, else an authed route resolves
            # public.
            if best is None or _shape_specificity(entry.shape) > _shape_specificity(best.shape):
                best = entry
        return best.meta if best is not None else None

    def serves_operation(self, name: str) -> bool:
        """Whether the committed route generation serves a core handler route registered for operation ``name``."""
        return any(e.meta.owner == CORE_OWNER and e.meta.name == name for e in self._generation.committed().shapes)

    def begin_staging(self) -> None:
        """Open a fresh staged route generation for an epoch build.

        The committed one keeps serving every reader until the atomic commit.
        """
        self._generation.begin()

    def commit_staging(self) -> None:
        """Promote the staged route generation to committed — one reference flip in the build's no-await swap.

        Bumps :attr:`version`: the committed generation changes here, so a table memoized on the version rebuilds.
        """
        self._generation.commit()
        self._version += 1

    def abort_staging(self) -> None:
        """Drop the staged route generation on a failed build; the committed one is untouched."""
        self._generation.abort()

    def reset_generation(self) -> None:
        """Clear the write-target route generation before a registration pass re-records it.

        The staged one during a build, the committed one at boot.
        """
        target = self._generation.write_target()
        target.served.clear()
        target.shapes.clear()
        target.control_plane_mount = None

    def rollback_owner(self, owner: RouteOwner) -> None:
        """Deregister EVERY route this owner recorded — from the dedup map and the write-target route generation.

        So a module whose import/bind/verify failed leaves no trace the match/collision surface or the
        OpenAPI enumeration can see. Paired by the caller with the FastMCP route-table rollback so all
        three surfaces drop the module together.

        Keyed on the plugin owner identity, which is one-to-one with a bound module,
        so it removes exactly that module's rows (including any stale prior-epoch
        ``_routes`` entry the failed pass did not re-record). Refuses the core owner:
        core routes share one owner and are not owner-isolable, so a core rollback
        would nuke the whole native surface — a misuse.
        """
        if owner.kind != "plugin":
            raise ValueError(f"rollback_owner refuses the {owner.kind} owner — only a plugin owner is rollable")
        self._routes = {key: meta for key, meta in self._routes.items() if meta.owner != owner}
        target = self._generation.write_target()
        target.served = {key: meta for key, meta in target.served.items() if meta.owner != owner}
        target.shapes[:] = [entry for entry in target.shapes if entry.meta.owner != owner]
        # Drop the owner's recorded route module(s) too: a rolled-back owner registers
        # nothing, so a later reload must not pop+reimport a module attributed to a run
        # that left no route standing.
        self._owner_route_modules.pop(owner, None)
        self._version += 1

    def owner_route_modules(self, owner: RouteOwner) -> frozenset[str]:
        """The import module(s) that registered ``owner``'s routes on the live epoch.

        The modules a reload must pop+reimport under the owner's binding so their ``@custom_route``
        decorators re-fire. Empty for an owner that registered no route yet (a first boot, or a
        never-loaded plugin). The reload uses this to re-fire ONLY the owner's own route-registering
        module(s), never a wider set.
        """
        return frozenset(self._owner_route_modules.get(owner, frozenset()))

    def audit_plugin_routes_preserved(self, expected_owners: set[RouteOwner]) -> None:
        """Guard the epoch rebuild against a SILENT plugin-route unmount.

        An epoch build re-imports the manifest modules to re-fire their route
        registrations into the STAGED generation. A plugin whose route lives in a
        sibling of its manifest leaf can silently fail to re-register (the sibling
        stayed cached in ``sys.modules``), dropping every one of that plugin's routes
        from the generation about to be committed — a 404 until process restart.

        Called during the build, BEFORE the atomic commit, with ``expected_owners``
        the plugin owners the NEW manifest still declares routes for. For each such
        owner that served a route in the live (committed) generation, the staged
        generation must serve at least one — else this raises so the build discards
        the staged generation and the OLD epoch keeps serving.

        Precise by construction: a plugin dropped from the manifest, or one whose new
        spec declares no routes, is not in ``expected_owners`` and never trips the
        guard; a remap or an update that keeps at least one route still passes (an
        owner's routes are all in one binding, so the sibling-cache bug drops them
        all-or-nothing). A no-op outside an epoch build (no staged generation).
        """
        if not self._generation.staging:
            return
        staged_owners = {entry.meta.owner for entry in self._generation.write_target().shapes}
        committed_plugin_owners = {
            entry.meta.owner for entry in self._generation.committed().shapes if entry.meta.owner.kind == "plugin"
        }
        dropped = sorted(
            f"{owner.owner_ref}:{owner.item_name}"
            for owner in committed_plugin_owners & expected_owners
            if owner not in staged_owners
        )
        if dropped:
            raise EpochRouteAuditError(
                "epoch rebuild dropped every HTTP route of plugin(s) still declared in the manifest: "
                f"{dropped} — their route-registering module did not re-register on reload; refusing to "
                "commit a route-dropping epoch (the previous epoch keeps serving)"
            )


def _replace_mounted(
    rows: dict[RouteKey, RouteMetadata], path: str, method_key: tuple[str, ...], meta: RouteMetadata
) -> None:
    """Put ``meta`` in ``rows`` in place of every mounted row of ``path``: a mount states what is mounted now."""
    for stale in [key for key, row in rows.items() if key[0] == path and row.mounted]:
        del rows[stale]
    rows[path, method_key] = meta


def _check_route_door(door: str, path: str, methods: tuple[str, ...], *, authed: bool) -> None:
    """Refuse a route naming an undeclared door, or one whose publicness its door's identity contradicts."""
    route = f"{'/'.join(methods)} {path}"
    try:
        declaration = lookup_door_staged(door)
    except UndeclaredDoorError as exc:
        raise RouteDoorError(f"route {route} names door {door!r}, which the door registry does not hold") from exc
    if declaration.identity == "caller" and not authed:
        raise RouteDoorError(
            f"route {route} is public but its door {door!r} declares identity 'caller': a public route binds no caller"
        )
    if declaration.identity == "public" and authed:
        raise RouteDoorError(
            f"route {route} is authenticated but its door {door!r} declares identity 'public', which reads no principal"
        )


# The behaviour recorded for a route that declares none: its behavioural metadata is never emitted.
_UNDECLARED_BEHAVIOUR = DeclaredRouteMetadata(
    reload_gated=False, reads_body=False, error_statuses=(), success_status=200
)


def _route_behaviour(path: str, declared: DeclaredRouteMetadata | None) -> DeclaredRouteMetadata:
    """The behaviour a route records: its declaration checked, or the undeclared defaults.

    A route holding the writer's exit answers the leaving ``503`` on a worker that decided to leave,
    as does a route that declares it relays that refusal.
    """
    if declared is None:
        return _UNDECLARED_BEHAVIOUR
    if declared.rate_limit_budget is not None:
        _check_rate_limit_budget(path, declared.rate_limit_budget)
    return replace(declared, answers_leaving=declared.holds_writer_exit or declared.answers_leaving)


def _check_rate_limit_budget(path: str, budget: RateLimitBudget) -> None:
    """Refuse a non-positive budget, and a budget on a route that owns no shape to be read from."""
    if budget.limit <= 0 or budget.burst <= 0:
        raise ValueError(f"route {path}: rate_limit_budget limit and burst must be positive")
    if is_fallback_shape(parse_shape(path)):
        raise ValueError(
            f"route {path}: a bare rest-converter fallback route cannot declare rate_limit_budget — it owns no shape"
        )


def _resolve_success_media_types(
    path: str,
    method_key: tuple[str, ...],
    declared: Mapping[str, tuple[str, ...]] | None,
    *,
    enveloped: bool,
) -> dict[str, tuple[str, ...]]:
    """Each method's success media types: the route's declaration, ``application/json`` for one it leaves out.

    Keys are the route's upper-cased methods. A key outside them, an empty tuple, and a non-JSON
    type on a raw (``enveloped=False``) JSON body are registration errors.
    """
    declared = declared or {}
    for key, media_types in declared.items():
        if key not in method_key:
            raise ValueError(
                f"route {path}: success_media_types names method {key!r}, which the route does not serve "
                f"(methods: {', '.join(method_key)})"
            )
        if not media_types:
            raise ValueError(f"route {path}: success_media_types for {key!r} must name at least one media type")
        if not enveloped and any(media != JSON_MEDIA_TYPE for media in media_types):
            raise ValueError(
                f"route {path}: success_media_types for {key!r} names a non-JSON type on an enveloped=False route "
                "— a raw body described by its response_model is JSON"
            )
    return {method: tuple(declared.get(method, (JSON_MEDIA_TYPE,))) for method in method_key}


# The one process-wide registry. ``HttpSurface.custom_route`` records into it;
# the emitter and the parity gate read it via ``load_api_routes``.
route_registry = RouteRegistry()
