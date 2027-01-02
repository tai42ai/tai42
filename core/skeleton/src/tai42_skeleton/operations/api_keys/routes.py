"""Route catalog + public-pin doors: list routes, list/pin/unpin public routes."""

from __future__ import annotations

from typing import Any, cast

from starlette.applications import Starlette
from starlette.routing import Mount, Route

from tai42_skeleton.access_control import management
from tai42_skeleton.access_control.role_gate import role_reach
from tai42_skeleton.access_control.settings import access_control_settings
from tai42_skeleton.operations.decorator import operation
from tai42_skeleton.operations.errors import BadRequestError, NotFoundError, NotSupportedError, OperationFailedError
from tai42_skeleton.operations.response_models.api_keys import RouteMappingList, RouteWriteAck, UrlAck
from tai42_skeleton.operations.response_models.shared import StringList

from .models import _DISABLED_CODE, _DISABLED_MESSAGE, PublicRoutePin, PublicRouteUnpin
from .scopes import recorded_route_change, route_pattern_arg, route_write_refusal


def _served_routes() -> list[Any]:
    """The route table of the app the live generation serves its requests from."""
    from tai42_skeleton.app.epoch import current_epoch_or_none

    epoch = current_epoch_or_none()
    surface = epoch.serving_surface() if epoch is not None else None
    if surface is None:
        raise OperationFailedError("this process serves no HTTP routes, so it has none to list")
    return list(cast(Starlette, surface).routes)


@operation(
    summary="List the app's HTTP routes and their scope mappings",
    tags=["access-control"],
    errors=[OperationFailedError],
    response_model=RouteMappingList,
)
async def list_routes() -> list[dict[str, Any]]:
    """Enumerate the app's own HTTP routes with each route's current scope mapping.

    Covers the mapper's route picker and its "unassigned routes" bucket (the ``mapped: null``
    entries).

    Read from the route table of the app this process serves. One entry per
    :class:`starlette.routing.Route`, sorted by ``path``. ``Mount`` entries (the sub-MCP
    mount, the MCP mount) are EXCLUDED — a mount is not a bindable url and the sub-MCP
    surface has its own door. The exclusion is an explicit ``isinstance`` filter: any
    route-table entry that is neither a ``Route`` nor a ``Mount`` raises loudly (a new
    Starlette routing type must be classified here, never silently dropped). ``methods``
    is the route's method set sorted with ``HEAD`` removed (Starlette auto-adds it to
    every GET route — noise for the mapper). ``mapped`` is the url's value from
    ``get_all_route_mappings`` looked up by the EXACT path string — a scope id, the
    public marker for a public pin, or ``null`` when the path has no mapping. Exact-key
    lookup only: this door does not attempt dynamic-pattern matching.

    ``declared_public`` is ``True`` for a route public by its own declaration: it answers
    everyone whatever scope it is mapped to (the access check's declared-public tier), so the
    scope writer refuses to map it.

    Each entry is JOINED with its :class:`RouteMetadata` (from the route registry's committed
    generation, the routes the epoch serves: a separate collection) to also carry the
    route's feature ``tags`` + ``summary`` + authorization ``action`` — the data the
    Studio Roles page groups the per-tag tri-state by and marks the ``fenced``/``secret``
    (admin-only) routes it must never offer a grant for. The join is keyed on the route
    TEMPLATE + its method set with ``HEAD`` stripped on BOTH sides (Starlette auto-adds
    ``HEAD`` to a GET), so the two collections compare like-for-like; a registered route
    whose method set fails to join is a loud STOP (a normalization drift), never a
    silently dropped row.
    """
    # OFF: access control disabled → no scope mappings exist, so the honest answer
    # is the empty route list (no AC store touched under the synthetic admin).
    settings = access_control_settings()
    if not settings.enable:
        return []
    from tai42_skeleton.access_control.verifier import declares_public_reach
    from tai42_skeleton.app.route_registry.registry import route_registry

    mappings = await management.get_all_route_mappings()
    # MOUNTED surfaces (the MCP transports, the sub-MCP mount) are dropped before the
    # join: they carry no tags and no grant can ever open them, so they join nothing and
    # must not turn the ``registered_paths`` drift check against their own live route.
    all_meta = [meta for meta in route_registry.live_routes() if not meta.mounted]
    meta_by_key = {(meta.path, frozenset(m for m in meta.methods if m != "HEAD")): meta for meta in all_meta}
    registered_paths = {meta.path for meta in all_meta}
    entries: list[dict[str, Any]] = []
    for route in _served_routes():
        if isinstance(route, Mount):
            continue
        if not isinstance(route, Route):
            raise TypeError(
                f"unclassified route-table entry {type(route).__name__!r}: {route!r} — a new starlette "
                "routing type must be classified in list_routes, not silently dropped"
            )
        methods = sorted(m for m in (route.methods or set()) if m != "HEAD")
        entry: dict[str, Any] = {"path": route.path, "methods": methods, "mapped": mappings.get(route.path)}
        meta = meta_by_key.get((route.path, frozenset(methods)))
        # ``declared_public``: the route answers everyone by its own declaration — the same
        # predicate the access check's declared-public tier reads — so a scope row cannot gate it.
        entry["declared_public"] = declares_public_reach(meta, route.path, settings)
        if meta is not None:
            entry.update(tags=list(meta.tags), summary=meta.summary, action=meta.action, role_reach=role_reach(meta))
        elif route.path in registered_paths:
            # The PATH is a registered route but this method set did not join — a genuine
            # method-normalization drift between the two collections. A loud STOP, never a
            # silently dropped metadata row.
            raise TypeError(
                f"gated route {'/'.join(methods)} {route.path} did not join its route-registry metadata — "
                "the method-set normalization drifted; a gated route must never be a dropped row"
            )
        else:
            # A path not in the registry at all carries no metadata to join (the boot
            # action-class audit guarantees every registered gated route is classified).
            entry.update(tags=[], summary="", action=None, role_reach=None)
        entries.append(entry)
    entries.sort(key=lambda entry: entry["path"])
    return entries


@operation(summary="List public-pinned routes", tags=["access-control"], response_model=StringList)
async def list_public_routes() -> list[str]:
    """Every route pinned to the public marker."""
    # OFF: access control disabled → no pins exist; the honest empty list.
    if not access_control_settings().enable:
        return []
    return await management.get_public_route_pins()


@operation(
    summary="Pin a route public",
    tags=["access-control"],
    destructive=True,
    errors=[BadRequestError, NotSupportedError],
    request_model=PublicRoutePin,
    response_model=RouteWriteAck,
)
async def pin_public_route(url: str, pattern: str | None, keep_pattern: bool = False) -> dict[str, Any]:
    """Pin ``url`` public (optionally with a dynamic match ``pattern``).

    A url pinned public leaves its scope and keeps no pattern it had unless the request gives one or
    says ``keep_pattern``; a scope left with no url is removed from every key that holds it.
    """
    # OFF: access control disabled → refuse the pin with a named, machine-readable
    # reason rather than operate the AC store under the synthetic admin.
    if not access_control_settings().enable:
        raise NotSupportedError(_DISABLED_MESSAGE, extra={"code": _DISABLED_CODE})
    try:
        change = await management.pin_route_public(url, route_pattern_arg(pattern, keep_pattern))
    except ValueError as exc:
        # A url under a reserved management prefix cannot be pinned public — the
        # control plane must not be usable to de-authenticate itself.
        raise route_write_refusal(exc) from exc
    return {"url": url, **await recorded_route_change(change)}


@operation(
    summary="Unpin a public route",
    tags=["access-control"],
    destructive=True,
    errors=[BadRequestError, NotFoundError, NotSupportedError],
    request_model=PublicRouteUnpin,
    response_model=UrlAck,
)
async def unpin_public_route(url: str) -> dict[str, str]:
    """Unpin a public ``url``; a url that is absent or scope-mapped is a loud 404."""
    # OFF: access control disabled → refuse the unpin with a named, machine-readable
    # reason rather than operate the AC store under the synthetic admin.
    if not access_control_settings().enable:
        raise NotSupportedError(_DISABLED_MESSAGE, extra={"code": _DISABLED_CODE})
    try:
        unpinned = await management.unpin_public_route(url)
    except ValueError as exc:
        # A malformed url names no route row; the writer refuses it rather than guessing a form.
        raise BadRequestError(str(exc)) from exc
    if not unpinned:
        raise NotFoundError(f"url is not pinned public: {url!r}")
    return {"url": url}
