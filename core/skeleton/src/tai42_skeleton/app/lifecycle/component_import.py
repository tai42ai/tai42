"""Import the manifest's plugin modules into the serving surface under the compat gate."""

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING

from tai42_contract.app import tai42_app

from tai42_skeleton.app import lifecycle as _lifecycle
from tai42_skeleton.app.lifecycle.state import LifecycleState
from tai42_skeleton.app.mount_map import MountBinding, bind_module, route_item_modules
from tai42_skeleton.operations import reregister_operations
from tai42_skeleton.operations.projection import project_operations
from tai42_skeleton.tools import mcp_health

if TYPE_CHECKING:
    from tai42_skeleton.marketplace.installed_packages import InstalledPackages

logger = logging.getLogger(__name__)

_CORE_SLOT_KINDS = ("backend", "sandbox", "storage", "monitoring")


@dataclass(frozen=True)
class ManifestRow:
    """One manifest-named module of an import pass, with what its drop and its import both read.

    ``route_siblings`` are the route-registering sibling modules dropped and imported again under
    ``binding``; ``left_out`` are the route-carrying item modules of its package, which only their
    own rows import.
    """

    module: str
    kind: str
    binding: MountBinding | None
    route_siblings: frozenset[str]
    left_out: frozenset[str]


@contextmanager
def _module_failure_aborts_boot(module: str, kind: str) -> Iterator[None]:
    """Raise any failure of a manifest-named module as :class:`CorePluginBootError`, naming it and its kind.

    A :class:`CrossOwnerRouteCollisionError` keeps its own type: the module imports fine and the
    collision is resolved by remapping the item's mount base, so the marketplace install door (a 409)
    and the post-record remount reload act on it; at boot, with no remount to follow, it still
    propagates and aborts boot. Imports are function-local to keep the app import chain free of
    the marketplace package.
    """
    from tai42_skeleton.app.route_registry import CrossOwnerRouteCollisionError
    from tai42_skeleton.marketplace.compat import CorePluginBootError

    try:
        yield
    except CrossOwnerRouteCollisionError:
        raise
    except Exception as exc:
        raise CorePluginBootError(
            f"{kind} plugin {module!r} failed to import: {exc}; "
            "a manifest-declared plugin that cannot load aborts boot — fix or update the plugin, "
            "remove it from the manifest, or point the manifest at a working one"
        ) from exc


class ComponentImportMixin(LifecycleState):
    """Lifecycle mixin that imports the manifest's plugin modules and runs their registration side-effects."""

    async def _initialize_components(self, installed: "InstalledPackages"):
        """Import the started manifest's modules; ``installed`` is the build's package→dist snapshot.

        ``start()`` takes the snapshot once, after the plugin layer is on ``sys.path``,
        and the same snapshot serves the schema gate and every compat verdict of the pass.
        """
        manifest = self._require_manifest()

        # Declare the core's doors whose owners this pass does not re-import, into the generation
        # under construction, before any module of the pass imports: every door a route names
        # exists before the route registers. Imported here: its declarers import the app instance.
        from tai42_skeleton.app.core_doors import declare_core_doors

        declare_core_doors()

        # Repopulate the operation registry that start() cleared at its top. A leaf
        # module declares its operations with @operation at IMPORT, and that
        # decorator fires exactly once per interpreter; a plain re-import of a router
        # that only ``from operations.<domain> import <op>`` never re-registers a
        # leaf that stayed cached in sys.modules, so without this the projection
        # below would find an empty registry and project nothing. The first call
        # re-imports the leaves to fire each @operation into the registry (never the
        # operations package or its infra, so the registry singleton the projection
        # and authz hold is preserved) and snapshots the records; a reload replays that
        # stable in-memory snapshot instead of re-importing, so the reload adds no
        # sys.modules churn on the loop-affine path. Runs BEFORE the routers below so
        # each route re-attaches its template + method to the metadata record already IN
        # the registry (the record the projection reads and the tool-edge authorization
        # synthesizes its concrete path from).
        reregister_operations()

        # Build the module → mount-binding map BEFORE any manifest module imports, so
        # each declared plugin route resolves its absolute path + public flag from the
        # declaration while its module imports below (bound through
        # ``_import_manifest_module``). Reserved-prefix violations fail the build here.
        self._mount_map = await self._build_mount_map(installed)

        # Register the manifest's installed connectors before importing
        # any manifest module. A connector is pure data (no import path), so it is
        # registered here during boot/reload through the module-global app handle's
        # ``connectors`` facet — the same ``AppConnectors.register_connector`` seam
        # any holder of the handle uses. ``start()`` cleared the write-target
        # generation above, so every (re)load re-registers from the current manifest.
        # A duplicate id across entries is a boot/epoch-build failure: the registry's
        # duplicate guard raises here rather than continuing.
        for entry in manifest.connectors:
            tai42_app.connectors.register_connector(entry)

        # Every row's compat verdict is read before any row's modules leave ``sys.modules``. Then
        # every row's cached modules leave ``sys.modules`` before any row imports, so each module
        # body runs once per pass, whichever row or import reaches it first: a row's import runs
        # only the modules this pass has not imported yet.
        roles = self._manifest_role_rows()
        rows = [row for kind_rows in roles.values() for row in kind_rows]
        for row in rows:
            self._refuse_incompatible_manifest_module(row, installed)
        for row in rows:
            self._drop_manifest_module(row)

        self._import_role(roles, "lifecycle")

        # Import-only verifier plugins: each import runs the module's
        # ``tai42_app.webhook_verifiers.register(...)`` side-effect — the registry
        # was reset at the top of start(), so every (re)load re-registers cleanly.
        self._import_role(roles, "webhook_verifier")

        # Import-only channel plugins: each import runs the module's
        # ``tai42_app.channels.register(...)`` side-effect and binds the plugin's
        # inbound HTTP route. Imported like the verifier modules — the registry
        # was reset at the top of start(), so every (re)load re-registers cleanly.
        self._import_role(roles, "channel")

        # Import the composed effective router set (defaults + extras + a single
        # last catch-all, per default_routers). Each import runs the module's
        # @custom_route decorators, registering routes into the FastMCP route table.
        # The epoch build rebuilds the serving ASGI app from that table and the atomic
        # swap installs it, so a router first imported on a live reload serves the
        # instant the swap completes — no restart.
        self._import_role(roles, "router")

        self._import_role(roles, "middleware")

        self._import_core_slots(roles)

        self._import_extension_modules(roles)

        self._import_role(roles, "tools")

        # Importing an agents-module fires its @tai42_app.agents.agent decorator, which
        # registers the agent + auto-generates its run tool. Done after tools so
        # an agent tool can reference a base tool already loaded above.
        self._import_role(roles, "agents")

        await self._load_manifest_mcps()

        # Project the operation surface into MCP tools. Runs AFTER the router
        # modules registered their operations and AFTER base tools/MCPs bound (so
        # extension combos over a projected op resolve at bind time), and BEFORE
        # validation and the preset-rehydration reload handlers re-bake — the
        # pinned order registries/routes -> operations -> projection -> extension
        # wraps -> preset rebakes.
        project_operations(self, manifest.api_tools)

        self._validate_tool_registry()

    def _manifest_role_rows(self) -> dict[str, list[ManifestRow]]:
        """Every row the manifest names for this pass, by kind, each kind's rows in import order.

        The kinds are the additive roles (lifecycle/webhook_verifier/channel/router/middleware/
        extensions/tools/agents) and the scalar slots (backend/sandbox/storage/monitoring); an unset
        slot names no module.
        """
        manifest = self._require_manifest()
        slots = {kind: getattr(manifest, f"{kind}_module") for kind in _CORE_SLOT_KINDS}
        modules = {
            "lifecycle": list(manifest.lifecycle_modules or []),
            "webhook_verifier": list(manifest.webhook_verifier_modules or []),
            "channel": list(manifest.channel_modules or []),
            "router": self._effective_router_modules(),
            "middleware": list(manifest.middlewares_modules or []),
            **{kind: [module] for kind, module in slots.items() if module},
            "extensions": list(manifest.extensions_modules or []),
            "tools": [cfg.module for cfg in manifest.tools],
            "agents": [cfg.module for cfg in manifest.agents],
        }
        return {
            kind: [self._manifest_row(module, kind) for module in kind_modules]
            for kind, kind_modules in modules.items()
        }

    def _manifest_row(self, module: str, kind: str) -> ManifestRow:
        """The ``kind`` row of ``module`` under the pass's mount map; an unreadable packaged spec aborts boot."""
        binding = self._mount_map.get(module)
        with _module_failure_aborts_boot(module, kind):
            return ManifestRow(
                module=module,
                kind=kind,
                binding=binding,
                route_siblings=self._route_sibling_modules(module, binding),
                left_out=route_item_modules(module),
            )

    def _import_role(self, roles: dict[str, list[ManifestRow]], kind: str) -> None:
        """Import the ``kind`` rows of ``roles``, aborting boot on the first module that cannot load.

        Each import runs the module's registration side-effect; the registries were reset at the top of
        start(), so every (re)load re-registers cleanly.
        """
        for row in roles.get(kind, []):
            self._import_manifest_module(row)

    def _import_core_slots(self, roles: dict[str, list[ManifestRow]]) -> None:
        """Import the four scalar-slot modules (backend/sandbox/storage/monitoring).

        Each aborts boot on import failure through the shared abort seam — the server cannot
        run without its scalar slots.
        """
        for kind in _CORE_SLOT_KINDS:
            self._import_role(roles, kind)

    def _import_extension_modules(self, roles: dict[str, list[ManifestRow]]) -> None:
        """Import the extensions modules, then validate the extension registry.

        A module that cannot load aborts boot through the shared abort seam; with every
        declared extensions module imported, a validation failure is genuine manifest
        misconfiguration and stays a loud abort.
        """
        self._import_role(roles, "extensions")
        self._extension_registry.validation()

    async def _load_manifest_mcps(self) -> None:
        """Probe and bind the manifest's MCP servers, recording the failed ones.

        Then prune the passive health store to the CONFIGURED titles.

        Health history follows the manifest: a title dropped from config drops its
        history; surviving titles keep continuity across reloads. Fires on every
        epoch build against the CONFIGURED titles (a failed/unavailable title keeps
        its history), so an empty manifest clears the store.
        """
        manifest = self._require_manifest()
        if manifest.mcp:

            async def probe_and_read_preset_names():
                probed = await self._load_mcps()
                return probed, await self.preset_manager.stored_preset_names()

            (successes, failures), preset_names = await probe_and_read_preset_names()

            for cfg, tools in successes:
                self._mcp_tools(cfg, tools, preset_names)

            for cfg, exc in failures:
                self._record_failed_mcp(cfg, exc)

        mcp_health.retain({cfg.title for cfg in manifest.mcp or []})

    def _validate_tool_registry(self) -> None:
        """Assemble the tool-validation ignore set and run ``_tool_registry.validation``.

        The ignore set is the failed-MCP tools whose absence is legitimate (their server
        was unreachable at probe time); every manifest tool module has imported, so a tool
        still missing here is a genuine validation failure.
        """
        self._tool_registry.validation(ignore=frozenset(self._missing_tools_ignore()))

    def _route_sibling_modules(self, module: str, binding: MountBinding | None) -> frozenset[str]:
        """The route-registering sibling modules of ``module`` bound by ``binding``, imported again under it.

        A bound plugin may register its routes in a SIBLING of the manifest leaf (the leaf imports the
        sibling for the ``@custom_route`` side-effect), so the leaf's import alone leaves that sibling
        cached and its routes drop from the rebuilt epoch. These are the modules the live epoch
        recorded for THIS owner, never a wider set; a self-registering leaf records only itself, so
        its set is empty. Only a route-registering module is re-fired this way, so a non-route import
        side-effect must live in a manifest-listed module to run on reload. A bindingless
        (core/scalar-slot) module records no owner-isolable rows and has none.
        """
        from tai42_skeleton.app.http import plugin_owner

        if binding is None:
            return frozenset()
        return _lifecycle.route_registry.owner_route_modules(plugin_owner(binding)) - {module}

    def _refuse_incompatible_manifest_module(self, row: ManifestRow, installed: "InstalledPackages") -> None:
        """Refuse ``row`` when its module is judged INCOMPATIBLE against the pass's ``installed`` snapshot.

        An incompatible module never imports (importing it is exactly what crash-loops or misbehaves):
        the refusal aborts the pass before any row's modules leave ``sys.modules``, as a typed
        :class:`CorePluginBootError` naming the module, its kind and the verdict; an unknown verdict
        proceeds with a logged note, never a silent pass. The import is function-local to keep the app
        import chain free of the marketplace package.
        """
        from tai42_skeleton.marketplace.compat import refuse_incompatible

        refuse_incompatible(row.module, row.kind, installed)

    def _drop_manifest_module(self, row: ManifestRow) -> None:
        """Drop the cached modules of ``row`` from ``sys.modules``.

        A route-carrying item's module of the package is dropped and imported by its own
        ``routers_modules``/``channel_modules`` row alone.
        """
        with _module_failure_aborts_boot(row.module, row.kind):
            _lifecycle.drop_package_modules(row.module, row.route_siblings, modules_left_out=row.left_out)

    def _import_manifest_module(self, row: ManifestRow) -> None:
        """Import one manifest row once its pass dropped it — the shared boot-abort seam.

        Every manifest-declared module — an additive role (lifecycle/webhook_verifier/
        channel/router/middleware/agents/extensions/tools) or a scalar slot
        (backend/sandbox/storage/monitoring) — flows through here. An exception its import
        raises — not only ImportError; contract drift surfaces as AttributeError/TypeError
        just as readily — aborts boot with a typed :class:`CorePluginBootError` naming the
        module, its kind and the reason: a manifest names a module the operator chose to
        load, so a module that cannot load is corrupt configuration, not a degradation to
        serve around. A module this pass already imported is not run again.
        """
        # A mount-bound module resolves its declared routes through the binding carried on the
        # contextvar for the span of its import; the bind also verifies every declared row
        # registered once the import completes. A route-carrying item's module of the package is
        # imported by its own ``routers_modules``/``channel_modules`` row under its binding, and
        # by nothing else.
        with _module_failure_aborts_boot(row.module, row.kind), bind_module(row.binding):
            _lifecycle.import_package_modules(row.module, row.route_siblings, modules_left_out=row.left_out)
