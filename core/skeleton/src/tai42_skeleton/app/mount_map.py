"""The MOUNT MAP: module → its declared HTTP mount.

Built BEFORE its modules are imported. :func:`bind_module` carries a module's
:class:`MountBinding` in a contextvar for the span of a manifest row's import, and
under it ``HttpSurface.custom_route`` resolves each declared route to its absolute
path and public flag instead of trusting the module's own arguments.

Each module is located through its packaged ``tai-plugin.yml``. A module that maps
to a route-DECLARING item (a router, a channel with routes) binds at the
``marketplace_installs`` row's persisted ``route_mounts[item_name]`` override or the
declaration's ``base``; every other module gets no binding. Off a binding,
``custom_route`` refuses a route whose handler's module lies beside a
``tai-plugin.yml``: a plugin's route is served only under the binding of the item
that declares it. A module beside no ``tai-plugin.yml`` (the core, an
operator-authored deployment module) registers a core route.

A resolved PUBLIC route under any reserved prefix fails the map build loudly.
"""

from __future__ import annotations

import contextlib
from collections.abc import Awaitable, Callable, Iterable, Iterator, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from tai42_contract.errors import CallerFacingError
from tai42_contract.plugins import PluginItemKind, PluginSpec, RouteDecl, RoutesDecl
from tai42_kit.plugins import PLUGIN_SPEC_FILENAME, parse_plugin_spec

from tai42_skeleton.access_control.path_canon import canonicalize_path, under_prefix
from tai42_skeleton.marketplace.installed_specs import located_package_root

if TYPE_CHECKING:
    from tai42_skeleton.app.route_registry.metadata import RouteMetadata

# The item kinds whose module registers HTTP routes: a router always declares
# routes, a channel optionally does. Every other kind never mounts a route.
ROUTE_CARRYING_KINDS = frozenset({PluginItemKind.CHANNEL, PluginItemKind.ROUTER})


def resolved_api_path(base: str, path: str) -> str:
    """The absolute served path of a declared relative ``path`` mounted at ``base``.

    The fixed ``/api/`` root (only an item's mount base is remappable), the mount ``base``,
    then the declared path.
    """
    return f"/api/{base}{path}"


class MountMapError(RuntimeError, CallerFacingError):
    """A mount-map build fault that must fail the boot/reload loudly.

    Raised for a resolved public route under a reserved prefix, and for a route item served under two bases.
    """


class MountRegistrationError(RuntimeError):
    """A ``custom_route`` call that violates its mount binding, or a plugin's route registered off one.

    An undeclared route, an explicit ``authed`` on a declared route, a declared route that never registered, or a
    route whose handler's module is packaged beside a ``tai-plugin.yml`` registered off a binding.
    """


@dataclass(frozen=True)
class MountBinding:
    """One module's declared mount: the item's rows and the base they resolve under."""

    owner_ref: str
    item_name: str
    base: str
    declared_routes: tuple[RouteDecl, ...]

    def resolved_path(self, path: str) -> str:
        """The absolute served path of a declared relative ``path`` under this binding's mount ``base``."""
        return resolved_api_path(self.base, path)

    def find_route(self, path: str, methods: frozenset[str]) -> RouteDecl | None:
        """The declared row matching ``path`` with EXACTLY ``methods``, or ``None``."""
        for route in self.declared_routes:
            if route.path == path and frozenset(route.methods) == methods:
                return route
        return None


@dataclass
class _MountContext:
    binding: MountBinding
    seen: set[tuple[str, frozenset[str]]] = field(default_factory=set)


_current: ContextVar[_MountContext | None] = ContextVar("mount_binding", default=None)


def current_mount_binding() -> MountBinding | None:
    """The mount binding of the module importing on this coroutine/thread, or ``None`` off a bound import.

    Off a bound import means the module maps to no route-declaring item: the core, an operator-authored module,
    or a plugin module of any other kind.
    """
    ctx = _current.get()
    return ctx.binding if ctx is not None else None


def note_registered(path: str, methods: frozenset[str]) -> None:
    """Record that the importing module registered the declared row ``(path, methods)``.

    The post-import completeness check reads this to know the row was served. A no-op off a bound import.
    """
    ctx = _current.get()
    if ctx is not None:
        ctx.seen.add((path, methods))


@contextlib.contextmanager
def bind_module(binding: MountBinding | None) -> Iterator[None]:
    """Carry ``binding`` for the span of one module import.

    A ``None`` binding is a plain pass-through (core semantics). On a clean import of a route-declaring
    binding, verify every declared row registered — a declared-but-unregistered
    row raises :class:`MountRegistrationError`.
    """
    if binding is None:
        yield
        return
    ctx = _MountContext(binding)
    token = _current.set(ctx)
    try:
        yield
        # Reached only when the body did not raise, exactly as an ``else`` clause would.
        _verify_all_registered(ctx)
    finally:
        _current.reset(token)


def _verify_all_registered(ctx: _MountContext) -> None:
    declared = {(route.path, frozenset(route.methods)) for route in ctx.binding.declared_routes}
    missing = declared - ctx.seen
    if missing:
        rows = sorted(f"{'/'.join(sorted(methods))} {path}" for path, methods in missing)
        raise MountRegistrationError(
            f"plugin {ctx.binding.owner_ref!r} item {ctx.binding.item_name!r} declares route(s) in "
            f"tai-plugin.yml that its module never registered: {rows}"
        )


async def build_mount_map(
    manifest_modules: Sequence[str],
    reserved_prefixes: Sequence[str],
    load_overrides: Callable[[], Awaitable[Mapping[str, Mapping[str, str]]]],
    *,
    read_spec: Callable[[str], PluginSpec | None] = lambda module: packaged_spec_for_module(module),
) -> dict[str, MountBinding]:
    """Build the module → :class:`MountBinding` map for one registration pass.

    Each module this pass imports is resolved through its packaged ``tai-plugin.yml`` (the actual installed code's
    declaration): a route-DECLARING item binds at its declared base; a module of a route-less item, of no item, or
    shipping no spec gets no binding.

    ``load_overrides`` is awaited for the persisted ``{ref: {item_name: base}}`` route-mount
    overrides — it is invoked ONLY when at least one module's item declares routes, so a
    deployment with none takes no install-store round-trip.
    ``reserved_prefixes`` are the never-public prefixes a resolved public route may
    not fall under. ``read_spec`` reads a module's packaged spec
    (:func:`packaged_spec_for_module`), its failure raised as the caller names one; it is
    called once per top-level package, whose modules share the spec.
    """
    specs: dict[str, PluginSpec | None] = {}
    resolved: dict[str, tuple[str, str, RoutesDecl]] = {}
    for module in manifest_modules:
        if module in resolved:
            continue
        top_level = module.partition(".")[0]
        if top_level not in specs:
            specs[top_level] = read_spec(module)
        spec = specs[top_level]
        if spec is None:
            continue
        declared = _routes_declared_for_module(spec, module)
        if declared is None:
            continue
        item_name, routes = declared
        resolved[module] = (spec.ref, item_name, routes)

    overrides = await load_overrides() if resolved else {}
    mapping = {
        module: _binding_for_item(ref, item_name, routes, overrides.get(ref, {}))
        for module, (ref, item_name, routes) in resolved.items()
    }
    _reject_reserved_public_routes(mapping, reserved_prefixes)
    return mapping


def _binding_for_item(ref: str, item_name: str, routes: RoutesDecl, route_mounts: Mapping[str, str]) -> MountBinding:
    return MountBinding(
        owner_ref=ref,
        item_name=item_name,
        base=route_mounts.get(item_name, routes.base),
        declared_routes=tuple(routes.paths),
    )


def _routes_declared_for_module(spec: PluginSpec, module: str) -> tuple[str, RoutesDecl] | None:
    """The name and the routes of the item of ``spec`` whose module is ``module``, or ``None`` when it declares none.

    A module of a route-less item, or of no item, binds nothing.
    """
    return next(
        ((item.name, item.routes) for item in spec.provides if item.module == module and item.routes is not None), None
    )


def packaged_spec_for_module(module: str) -> PluginSpec | None:
    """The ``PluginSpec`` packaged beside the module's top-level import package.

    Named ``<top_level>/tai-plugin.yml``, or ``None`` when the package ships none (an operator-authored module).
    Located as :func:`~tai42_skeleton.marketplace.installed_specs.located_package_root` locates it, through the
    import finders and the package's loader, never importing the package, so reading a spec runs no plugin code.
    """
    top_level = module.partition(".")[0]
    root = located_package_root(top_level)
    if root is None:
        return None
    return parse_plugin_spec(
        root.joinpath(PLUGIN_SPEC_FILENAME).read_bytes(), source=f"{top_level}/{PLUGIN_SPEC_FILENAME}"
    )


def refuse_plugin_route_off_binding(module: str, methods: Sequence[str], path: str) -> None:
    """Refuse a route registered off a mount binding by a handler whose ``module`` lies beside a ``tai-plugin.yml``.

    A plugin's route is served only under the binding of the router or channel item whose declaration covers it;
    a module beside no spec (the core, an operator-authored module) registers a core route.
    """
    spec = packaged_spec_for_module(module)
    if spec is not None:
        raise MountRegistrationError(
            f"plugin {spec.ref!r} registers {'/'.join(methods)} {path} from module {module!r} outside the import of a "
            "router or channel item of its tai-plugin.yml; a plugin's route is served only under such an item's "
            "declared routes"
        )


def spec_route_item_modules(spec: PluginSpec) -> list[str]:
    """The module of every route-carrying item ``spec`` declares, in declaration order."""
    # A route-carrying kind is a module-payload kind, which the item model requires a module of.
    return [item.module for item in spec.provides if item.kind in ROUTE_CARRYING_KINDS and item.module is not None]


def route_item_modules(module: str) -> frozenset[str]:
    """The module of every route-carrying item the plugin packaged beside ``module`` declares.

    A route-carrying item's module imports only under its own mount binding, so only its own manifest entry
    imports it. Empty when the package ships no ``tai-plugin.yml``.
    """
    spec = packaged_spec_for_module(module)
    return frozenset() if spec is None else frozenset(spec_route_item_modules(spec))


def package_mounts(package: str, routes: Iterable[RouteMetadata]) -> dict[str, str]:
    """The route items of the plugin packaged as ``package`` and the absolute base each serves under in ``routes``.

    ``{item: "/api/<base>"}`` over the rows ``routes`` holds for that plugin; ``{}`` when the package ships no
    ``tai-plugin.yml``. An item missing from ``routes`` (a router not listed, a channel not loaded) has no entry.
    Pass the committed generation (``RouteRegistry.live_routes``), never the dedup map, which keeps a remapped or
    dropped item's old rows.
    """
    spec = packaged_spec_for_module(package)
    if spec is None:
        return {}
    bases: dict[str, set[str]] = {}
    for meta in routes:
        if meta.owner.owner_ref != spec.ref or meta.owner.item_name is None or meta.mount_base is None:
            continue
        bases.setdefault(meta.owner.item_name, set()).add(meta.mount_base)
    mounts: dict[str, str] = {}
    for item, item_bases in bases.items():
        if len(item_bases) > 1:
            raise MountMapError(
                f"route item {item!r} of {spec.ref} is served under two bases in one generation: {sorted(item_bases)}"
            )
        (mounts[item],) = item_bases
    return mounts


def _reject_reserved_public_routes(mapping: Mapping[str, MountBinding], reserved_prefixes: Sequence[str]) -> None:
    offenders: list[str] = []
    for binding in mapping.values():
        for route in binding.declared_routes:
            if not route.public:
                continue
            # Canonicalize (dot-resolution + slash-collapse) BEFORE the prefix test, so
            # "reserved always wins" holds against a non-canonical resolved path exactly
            # as the runtime verifier judges it — a base carrying a ``..`` cannot dodge
            # the reserved prefix by resolving under it only after normalization.
            resolved = canonicalize_path(binding.resolved_path(route.path))
            if any(under_prefix(resolved, prefix) for prefix in reserved_prefixes):
                offenders.append(f"{binding.owner_ref}:{binding.item_name} {resolved}")
    if offenders:
        raise MountMapError(
            "declared public route(s) resolve under a reserved never-public prefix "
            f"{sorted(reserved_prefixes)}: {sorted(offenders)} — a public route may not mount there"
        )
