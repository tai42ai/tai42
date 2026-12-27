"""Resolve, collision-check, and gate a plugin's declared HTTP routes at install.

Pure, side-effect-free functions over a validated :class:`PluginSpec` and its
route-mount overrides — no I/O, no app handle — so the installer's route
pre-flight and the preview door share one algebra and each piece is unit-testable
in isolation.

An item's declared routes mount under a per-item base: the resolved absolute path
is ``/api/`` + the item's mount base + the declared relative path. The base is the
declaration's default unless the operator remapped it (or, on an update, the base
already stored for a surviving item). One-owner-per-route is enforced by the same
path-SHAPE algebra the registry uses (:mod:`tai42_skeleton.app.route_shapes`):
a candidate route collides when its shape overlaps an already-owned route's shape
AND their method sets intersect.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from tai42_contract.plugins import ROUTE_BASE_SEGMENT_RE, PluginItem, PluginSpec

from tai42_skeleton.access_control.path_canon import canonicalize_path, under_prefix
from tai42_skeleton.app.mount_map import resolved_api_path
from tai42_skeleton.app.route_shapes import Shape, collision, parse_shape
from tai42_skeleton.marketplace.errors import RouteMountError


@dataclass(frozen=True)
class ResolvedRoute:
    """One declared route with its mount base applied.

    The owning ``item`` and its ``kind``, the resolved ``base`` (override, stored, or
    default) and the ``default_base`` it declares, the relative ``path``, its resolved
    ``full_path``, the ``methods``, and whether it is ``public`` (answers unauthenticated).
    """

    item: str
    kind: str
    base: str
    default_base: str
    path: str
    full_path: str
    methods: tuple[str, ...]
    public: bool


@dataclass(frozen=True)
class OwnedRoute:
    """One ``/api`` route the live registry already owns, or that the plugin being checked would own.

    Its parsed ``shape`` and served ``methods``, the ``owner_label`` (``core``,
    ``plugin:<ref>``, or the item for another route of the plugin being checked), the owning
    ``owner_ref`` (``None`` for a route no installed plugin owns), and the registered
    ``path`` — the identity a candidate route is collision-checked against.
    """

    shape: Shape
    methods: frozenset[str]
    owner_label: str
    owner_ref: str | None
    path: str


def _route_carrying_items(spec: PluginSpec) -> dict[str, PluginItem]:
    """The spec's items that declare HTTP routes, keyed by item name.

    A router always declares routes, a channel optionally does.
    """
    return {item.name: item for item in spec.provides if item.routes is not None}


def _validate_base(base: str, item_name: str) -> None:
    """Reject a mount base that is not the contract's relative base charset.

    A leading/trailing slash or a segment outside :data:`ROUTE_BASE_SEGMENT_RE`.
    """
    if base.startswith("/") or base.endswith("/"):
        raise RouteMountError(
            f"route_mounts base {base!r} for item {item_name!r} must be relative (no leading or trailing '/')"
        )
    for segment in base.split("/"):
        if not ROUTE_BASE_SEGMENT_RE.fullmatch(segment):
            raise RouteMountError(
                f"route_mounts base segment {segment!r} for item {item_name!r} must match "
                f"{ROUTE_BASE_SEGMENT_RE.pattern} (no templates)"
            )


def resolve_mounts(
    spec: PluginSpec,
    overrides: Mapping[str, str] | None,
    *,
    prior: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """The resolved ``{item_name: base}`` for EVERY route-carrying item.

    An override wins; else a ``prior`` stored base (an update keeps a surviving
    item's mount); else the declaration's default base. An override naming an item
    that is not route-carrying, or a base outside the mount charset, is a loud
    :class:`RouteMountError` (the caller's 400).
    """
    items = _route_carrying_items(spec)
    overrides = overrides or {}
    for name, base in overrides.items():
        if name not in items:
            raise RouteMountError(f"route_mounts names {name!r}, which is not a route-carrying item of {spec.ref}")
        _validate_base(base, name)
    prior = prior or {}
    mounts: dict[str, str] = {}
    for name, item in items.items():
        if item.routes is None:
            raise AssertionError
        if name in overrides:
            mounts[name] = overrides[name]
        elif name in prior:
            mounts[name] = prior[name]
        else:
            mounts[name] = item.routes.base
    return mounts


def resolved_routes(spec: PluginSpec, mounts: Mapping[str, str]) -> list[ResolvedRoute]:
    """Every declared route of the spec resolved against ``mounts``.

    ``mounts`` must cover every route-carrying item — see :func:`resolve_mounts`.
    """
    out: list[ResolvedRoute] = []
    for item in spec.provides:
        if item.routes is None:
            continue
        base = mounts[item.name]
        default_base = item.routes.base
        out.extend(
            ResolvedRoute(
                item=item.name,
                kind=item.kind.value,
                base=base,
                default_base=default_base,
                path=route.path,
                full_path=resolved_api_path(base, route.path),
                methods=tuple(route.methods),
                public=route.public,
            )
            for route in item.routes.paths
        )
    return out


def owned_routes_from_registry(registry: Any) -> list[OwnedRoute]:
    """The live registry's committed shape generation as :class:`OwnedRoute` rows.

    The ownership set a candidate is checked against. A candidate ``/api`` route can only
    overlap another ``/api`` shape, so the non-``/api`` core entries also present here never
    collide with one — they ride the same generation.
    """
    result: list[OwnedRoute] = []
    for entry in registry.api_shape_index():
        owner = entry.meta.owner
        if owner.kind == "plugin":
            label = f"plugin:{owner.owner_ref}"
            ref = owner.owner_ref
        else:
            label = "core"
            ref = None
        result.append(
            OwnedRoute(
                shape=entry.shape,
                methods=entry.methods,
                owner_label=label,
                owner_ref=ref,
                path=entry.meta.path,
            )
        )
    return result


def find_collisions(
    routes: Sequence[ResolvedRoute],
    owned: Sequence[OwnedRoute],
    *,
    exclude_ref: str | None,
) -> dict[ResolvedRoute, dict[str, Any]]:
    """Each candidate route that collides with an owned route or another candidate (shape overlap + shared method).

    Each with its row ``{item, full_path, methods, conflict_owner, conflict_path}``. Routes
    owned by ``exclude_ref`` are skipped — an update excludes the plugin's OWN
    currently-installed routes so a surviving route never self-collides. At most one
    clash is reported per candidate (the first found: an owned route, then a candidate).
    """
    candidates = [
        OwnedRoute(
            shape=parse_shape(route.full_path),
            methods=frozenset(route.methods),
            owner_label=f"this plugin's item {route.item}",
            owner_ref=None,
            path=route.full_path,
        )
        for route in routes
    ]
    others = [owner for owner in owned if exclude_ref is None or owner.owner_ref != exclude_ref]
    out: dict[ResolvedRoute, dict[str, Any]] = {}
    for route, candidate in zip(routes, candidates, strict=True):
        for owner in (*others, *candidates):
            if owner is candidate:
                continue
            if collision(candidate.shape, candidate.methods, owner.shape, owner.methods):
                out[route] = _collision_row(route, owner.owner_label, owner.path)
                break
    return out


def _collision_row(route: ResolvedRoute, conflict_owner: str, conflict_path: str) -> dict[str, Any]:
    return {
        "item": route.item,
        "full_path": route.full_path,
        "methods": list(route.methods),
        "conflict_owner": conflict_owner,
        "conflict_path": conflict_path,
    }


def reserved_prefix_rows(
    routes: Sequence[ResolvedRoute],
    reserved_prefixes: Sequence[str],
) -> dict[ResolvedRoute, dict[str, Any]]:
    """Each public route that resolves under a reserved never-public prefix, with its row.

    The row is that of :func:`find_collisions`, the prefix its ``conflict_path``.
    """
    prefixes = {route: _reserved_prefix_of(route, reserved_prefixes) for route in routes}
    return {
        route: _collision_row(route, "reserved prefix", prefix)
        for route, prefix in prefixes.items()
        if prefix is not None
    }


def _reserved_prefix_of(route: ResolvedRoute, reserved_prefixes: Sequence[str]) -> str | None:
    """The reserved never-public prefix the public ``route`` resolves under, or ``None``."""
    if not route.public:
        return None
    # Canonicalize (dot-resolution + slash-collapse) BEFORE the prefix test so a
    # non-canonical resolved path cannot dodge a reserved prefix it only falls
    # under after normalization — "reserved always wins", matching the runtime
    # verifier and the boot mount-map audit.
    full_path = canonicalize_path(route.full_path)
    return next((prefix for prefix in reserved_prefixes if under_prefix(full_path, prefix)), None)


def reserved_public_offenders(
    routes: Sequence[ResolvedRoute],
    reserved_prefixes: Sequence[str],
) -> list[ResolvedRoute]:
    """The public routes that resolve under a reserved never-public prefix.

    A resolved path equal to a prefix or nested beneath it.
    """
    return [route for route in routes if _reserved_prefix_of(route, reserved_prefixes) is not None]


def public_rows(routes: Sequence[ResolvedRoute]) -> list[dict[str, Any]]:
    """The public routes as acceptance rows: ``{item, full_path, methods}``."""
    return [
        {"item": route.item, "full_path": route.full_path, "methods": list(route.methods)}
        for route in routes
        if route.public
    ]


def mounted_rows(routes: Sequence[ResolvedRoute]) -> list[dict[str, Any]]:
    """The install/update receipt's route list.

    ``{item, full_path, methods, public}`` for every mounted route (empty when the
    plugin declares none).
    """
    return [
        {"item": route.item, "full_path": route.full_path, "methods": list(route.methods), "public": route.public}
        for route in routes
    ]


def preview_items(routes: Sequence[ResolvedRoute]) -> list[dict[str, Any]]:
    """The preview's per-item projection: one entry per route-carrying item.

    Each entry carries the item's resolved ``base``, declared ``default_base``, and
    its routes.
    """
    items: list[dict[str, Any]] = []
    index: dict[str, dict[str, Any]] = {}
    for route in routes:
        entry = index.get(route.item)
        if entry is None:
            entry = {
                "item": route.item,
                "kind": route.kind,
                "base": route.base,
                "default_base": route.default_base,
                "routes": [],
            }
            index[route.item] = entry
            items.append(entry)
        entry["routes"].append(
            {
                "path": route.path,
                "full_path": route.full_path,
                "methods": list(route.methods),
                "public": route.public,
            }
        )
    return items


def row_key(row: Mapping[str, Any]) -> tuple[str, tuple[str, ...]]:
    """The identity of an acceptance row for delta comparison across versions.

    Its resolved ``full_path`` and sorted ``methods``.
    """
    return (row["full_path"], tuple(sorted(row["methods"])))
