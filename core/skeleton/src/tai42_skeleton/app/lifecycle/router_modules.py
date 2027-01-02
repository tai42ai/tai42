"""Compose the effective router set and the module-to-mount-binding map for a registration pass."""

from tai42_contract.plugins import PluginSpec

from tai42_skeleton.app.lifecycle.component_import import _module_failure_aborts_boot
from tai42_skeleton.app.lifecycle.state import LifecycleState
from tai42_skeleton.app.manifest_modules import manifest_modules_by_kind
from tai42_skeleton.app.mount_map import MountBinding, build_mount_map, packaged_spec_for_module
from tai42_skeleton.app.route_defaults import effective_router_modules


class RouterModulesMixin(LifecycleState):
    """Compose the router set and mount-binding map for a registration pass."""

    def _effective_router_modules(self) -> list[str]:
        """The router modules to import this boot, composed from the started manifest.

        Recomputed fresh on every start()/reload so the composition holds across
        reloads. Delegates to :func:`~tai42_skeleton.app.route_defaults.effective_router_modules`
        so the serving importer and offline chain discovery share one composition.
        """
        if self._manifest is None:
            raise RuntimeError("TaiMCP is not started — call start()/app_context first.")
        return effective_router_modules(self._manifest)

    def effective_router_modules(self) -> list[str] | None:
        """The started manifest's effective router set, or None before start()."""
        if self._manifest is None:
            return None
        return self._effective_router_modules()

    async def _build_mount_map(self) -> dict[str, MountBinding]:
        """The module → :class:`MountBinding` map for this registration pass.

        Built from the packaged ``tai-plugin.yml`` of every module the manifest names, of any kind: a module of a
        route-declaring item binds, with the persisted route-mount overrides applied; every other module gets no
        binding. The install store is read ONLY when a module's item declares routes. An unreadable packaged spec
        aborts boot naming its module, and a resolved public route under a reserved never-public prefix fails the
        build.
        """
        if self._manifest is None:
            raise RuntimeError("TaiMCP is not started — call start()/app_context first.")
        from tai42_skeleton.access_control.settings import access_control_settings

        kinds = {module: kind for kind, named in manifest_modules_by_kind(self._manifest).items() for module in named}

        def read_spec(module: str) -> PluginSpec | None:
            with _module_failure_aborts_boot(module, kinds[module]):
                return packaged_spec_for_module(module)

        reserved = access_control_settings().reserved_public_pin_prefixes
        return await build_mount_map(list(kinds), reserved, self._installed_route_mounts, read_spec=read_spec)

    async def _installed_route_mounts(self) -> dict[str, dict[str, str]]:
        """Every marketplace-install row's ``{ref: {item_name: base}}`` route-mount overrides.

        The persisted operator remaps the boot mount-map reproduces. Empty when the
        skeleton database is not configured (a file-mode deployment has no rows).
        """
        from tai42_kit.db import component_store_configured

        from tai42_skeleton.db.discovery import SKELETON_COMPONENT
        from tai42_skeleton.marketplace.store import MarketplaceInstallStore

        if not component_store_configured(SKELETON_COMPONENT):
            return {}
        records = await MarketplaceInstallStore().list_installed()
        return {record.ref: dict(record.route_mounts) for record in records}
