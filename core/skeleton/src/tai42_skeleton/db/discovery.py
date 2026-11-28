"""Discovery of the migration chains a TAI process owns.

The skeleton's own chain lives at a fixed packaged path and is registered
directly. A table-owning plugin declares its chain OPT-IN via the contract's
``migrations`` field (a package-relative directory); its component identity is its
pip distribution name. ``tai db migrate`` discovers the chain of every INSTALLED plugin
whose packages its metadata records — every distribution in the environment or the plugin
layer's current build, and each server package from its own current environment, that packages
a ``tai-plugin.yml``, read from installed metadata and never imported, whether or not a manifest
loads it, so the schema follows what is installed — plus the chain
of every plugin the persisted manifest loads. An editable install served by an import hook
records its packages nowhere, so the enumeration cannot list them: such a distribution the
manifest does not load is named in the result (:class:`UnlocatablePackages`), and its chain
is discovered once a manifest loads a module of it. This module turns those declarations into
:class:`~tai42_kit.db.MigrationEntry` values, resolving a plugin's packaged directory against
the directory its spec is installed in, and failing loudly when a spec is malformed.

One resolution, :func:`plugin_chain`, serves both consumers; only the connection identity
differs. ``tai db migrate`` runs each entry under the migrator (DDL-privileged) identity of
the database its component is bound to (:func:`~tai42_kit.db.component_migrator_settings`).
The boot-time schema gate (:mod:`tai42_skeleton.db.boot_gate`) checks the chains of the
plugins a deployment of the manifest loads (:func:`manifest_plugin_specs`) on each component's runtime store
identity (:func:`~tai42_kit.db.component_store_settings`); every one of those is installed,
and migrate resolves those same plugins through the same function, so migrate has applied
each chain boot verifies.
"""

from __future__ import annotations

import importlib.metadata
import importlib.resources
import importlib.util
import logging
import re
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from importlib.resources.abc import Traversable
from typing import TYPE_CHECKING

from pydantic import ValidationError
from tai42_contract.plugins import PluginSpec
from tai42_kit.db import (
    MigrationDiscoveryError,
    MigrationEntry,
    component_binding_declared,
    component_migrator_settings,
)
from tai42_kit.plugins import PLUGIN_SPEC_FILENAME

from tai42_skeleton.marketplace.installed_specs import (
    InstalledSpecError,
    LocatedSpec,
    UnlocatablePackages,
    distribution_spec,
    installed_plugin_specs,
    packaged_spec_root,
    parse_packaged_spec,
    unlocatable_fact,
)

if TYPE_CHECKING:
    from tai42_contract.manifest import Manifest
    from tai42_kit.clients.settings import PostgresConnectionSettings

    from tai42_skeleton.marketplace.installed_packages import InstalledPackages

logger = logging.getLogger(__name__)

# The skeleton's chain is component ``skeleton`` — the identity in the history
# table, fixed once and forever.
SKELETON_COMPONENT = "skeleton"

# The skeleton chain's packaged directory, relative to the ``tai42_skeleton``
# import root.
_SKELETON_MIGRATIONS_SUBPATH = ("sql", "migrations")


def skeleton_migrations_dir() -> Traversable:
    """The packaged directory holding the skeleton chain's SQL files."""
    root = importlib.resources.files("tai42_skeleton")
    return root.joinpath(*_SKELETON_MIGRATIONS_SUBPATH)


def skeleton_entry() -> MigrationEntry:
    """The skeleton chain as a runner entry against the skeleton component's bound migrator identity."""
    return MigrationEntry(
        component=SKELETON_COMPONENT,
        migrations_dir=skeleton_migrations_dir(),
        settings=component_migrator_settings(SKELETON_COMPONENT),
    )


def _normalize_dist(name: str) -> str:
    """PEP 503 normalized distribution name.

    For matching across the hyphen / underscore / dot variants pip treats as one project.
    """
    return re.sub(r"[-_.]+", "-", name).lower()


@dataclass(frozen=True)
class SkippedChain:
    """A declared chain whose ``migrations_component`` override binding is unset: the component is off.

    The override names an off-unless-declared component, so an unset binding is a valid,
    off state rather than a failure: the chain is not applied anywhere (never under the
    default-database fallback) and every door succeeds while naming it. A DISTINCT surfaced
    outcome, never the silent ``None`` no-migrations one. ``component`` is the override
    identity whose ``TAI_DB_BINDING_*`` turns the component on — carried so the visible
    line names the chain that did not run.
    """

    component: str


@dataclass(frozen=True)
class MigrationChainDiscovery:
    """The outcome of resolving migration chains: the entries to run, the skips, and the unlocatable installs.

    ``entries`` are the runnable chains; ``skipped`` are the declared chains whose
    override binding is unset (surfaced, never silently dropped), so a caller can
    both apply what runs and name what did not; ``unlocatable`` are the installed
    distributions whose packages could not be enumerated, named the same way.
    """

    entries: list[MigrationEntry]
    skipped: list[SkippedChain]
    unlocatable: list[UnlocatablePackages] = field(default_factory=list)


def chain_skip_message(skip: SkippedChain) -> str:
    """The visible line naming an off component's chain: WHICH chain did not run and WHY.

    So an off component is never silent and its store never migrates into the default
    database by fallback.
    """
    return (
        f"the {skip.component!r} component is off — its migrations-component database binding "
        "(TAI_DB_BINDING_*) is not declared, so its migration chain is not applied; declare the "
        "binding to turn the component on and migrate its store to that database."
    )


def unlocatable_message(item: UnlocatablePackages) -> str:
    """The visible line naming an installed distribution whose packages cannot be enumerated, and what covers it."""
    return (
        f"{unlocatable_fact(item)}, so a migration chain it declares is discovered only through a manifest that "
        "loads a module of it (run 'tai db migrate' with that manifest, or install it with a path-based editable "
        "mode)."
    )


def _log_chain_skip(skip: SkippedChain) -> None:
    """Log a skipped override chain as a warning, matching the CLI skip line text."""
    logger.warning("db migrate: %s", chain_skip_message(skip))


def chain_component(spec: PluginSpec) -> str | None:
    """The component identity a plugin's chain is recorded under, or ``None`` when it declares no chain.

    The declared ``migrations_component`` override, else the distribution name. ``migrations``
    requires a ``package`` (a cross-field contract rule — a descriptor-only plugin owns no
    packaged SQL), so a chain without one is a loud discovery failure.
    """
    if spec.migrations is None:
        return None
    if spec.package is None:
        raise MigrationDiscoveryError("migrations require a package")
    return spec.migrations_component or spec.package


SettingsSelector = Callable[[str], "PostgresConnectionSettings"]


def plugin_chain(
    spec: PluginSpec,
    *,
    settings_for: SettingsSelector,
    package_root: Traversable,
) -> MigrationEntry | SkippedChain | None:
    """Resolve a plugin's declared chain to one of THREE distinct outcomes.

    An entry, a :class:`SkippedChain` (an override whose component binding is unset — surfaced, never a
    silent ``None``), or ``None`` when the plugin declares no chain.
    ``migrations_component`` (when set) names the database component the chain
    migrates instead of the distribution; it flows into BOTH the entry's ``component``
    history identity AND its ``settings`` connection — one without the other migrates
    the right identity into the wrong database. An override resolves ONLY while its
    binding is EXPLICITLY declared; unset, the chain is skipped rather than run under
    the default-database fallback. With no override the component is the distribution
    name.

    ``settings_for`` selects the connection identity for the component: the migrator
    identity for ``tai db migrate``, the runtime store identity for the boot gate. The
    component and directory are the same either way.

    ``package_root`` is the plugin's import-package root, the directory holding its packaged
    spec; the package-relative ``migrations`` path resolves against it. ``tai db migrate``,
    the installer and the boot gate all pass it, so none imports the plugin and all resolve
    the same folder.
    """
    # Resolved BEFORE the package/directory read so a skipped override chain never needs
    # the feature package's SQL resolved.
    component = chain_component(spec)
    # ``chain_component`` names a component only when ``migrations`` and ``package`` are set.
    if component is None or spec.migrations is None or spec.package is None:
        return None
    if spec.migrations_component is not None and component_binding_declared(component) is None:
        return SkippedChain(component=component)
    migrations_dir = package_root.joinpath(*spec.migrations.split("/"))
    return MigrationEntry(
        component=component,
        migrations_dir=migrations_dir,
        settings=settings_for(component),
    )


def _manifest_loaded_modules(manifest: Manifest) -> list[str]:
    """Every module the component importer loads at boot, in the same set it imports.

    Mirrors the imports :class:`~tai42_skeleton.app.lifecycle.component_import.ComponentImportMixin`
    runs in ``_initialize_components``: the additive roles (lifecycle, webhook-verifier,
    channel, the effective router set, middleware), the four scalar slots
    (backend/sandbox/storage/monitoring), the extension modules, the tool modules, and
    each agent's module. ``connectors`` (pure data, no import path), ``mcp`` servers, and
    ``api_tools`` are not module imports and are not included.
    """
    from tai42_skeleton.app.route_defaults import effective_router_modules

    scalar_slots = (
        manifest.backend_module,
        manifest.sandbox_module,
        manifest.storage_module,
        manifest.monitoring_module,
    )
    return [
        *(manifest.lifecycle_modules or []),
        *(manifest.webhook_verifier_modules or []),
        *(manifest.channel_modules or []),
        *effective_router_modules(manifest),
        *(manifest.middlewares_modules or []),
        *(module for module in scalar_slots if module),
        *(manifest.extensions_modules or []),
        *(cfg.module for cfg in manifest.tools),
        *(cfg.module for cfg in manifest.agents),
    ]


def _deployment_top_levels(manifest: Manifest) -> list[str]:
    """Every top-level import package a deployment of ``manifest`` loads, each once, in first-seen order.

    The top-level package of each module the component importer loads
    (:func:`_manifest_loaded_modules`), each package ``studio_plugins`` names (the Studio-plugin
    registry serves its dist from that package), and the config provider ``TAI_CONFIG_MODE``
    selects (:func:`~tai42_skeleton.config.factory.provider_module`). The config provider is
    imported before any manifest is read, because the manifest is read through it; every other
    package here imports after the epoch build's preflight.
    """
    from tai42_skeleton.config.config_mode import config_mode
    from tai42_skeleton.config.factory import provider_module

    modules = [*_manifest_loaded_modules(manifest), *manifest.studio_plugins, provider_module(config_mode())]
    return list(dict.fromkeys(module.partition(".")[0] for module in modules))


def _distributions_for_top_level(top_level: str, installed: InstalledPackages) -> list[str]:
    """The distribution names a top-level import package maps to, de-duplicated.

    From ``installed``, an :class:`~tai42_skeleton.marketplace.installed_packages.InstalledPackages`
    snapshot — a metadata read that NEVER imports the package, taken once per pass because each
    read scans every installed distribution. A namespace package shared by several distributions
    lists each; an editable or repeated install can list the same distribution twice, so the
    result is de-duplicated on the normalized name while keeping first-seen order.
    """
    seen: set[str] = set()
    ordered: list[str] = []
    for dist_name in installed.distributions_for(top_level):
        normalized = _normalize_dist(dist_name)
        if normalized not in seen:
            seen.add(normalized)
            ordered.append(dist_name)
    return ordered


def _top_level_spec(top_level: str, installed: InstalledPackages) -> LocatedSpec | None:
    """The spec the distribution of top-level import package ``top_level`` ships, and its package root, import-free.

    The top-level import name is mapped to its distribution(s) through ``installed`` (an
    :class:`~tai42_skeleton.marketplace.installed_packages.InstalledPackages` snapshot, never
    an import), and each mapped distribution is read from that same snapshot; the first one
    that packages ``<top_level>/tai-plugin.yml`` (:func:`_packaged_spec_root`) has that file
    parsed, and the directory holding it is the root its ``migrations`` path resolves
    against — the same root and parse the installed-spec walk
    (:mod:`~tai42_skeleton.marketplace.installed_specs`) gives ``tai db migrate``.
    ``None`` when the top-level maps to no distribution, or no mapped distribution ships the
    spec (an operator-authored module). A spec that EXISTS but is malformed, or whose file
    cannot be read, is a loud :class:`~tai42_kit.db.MigrationDiscoveryError` naming the
    distribution.
    """
    for dist_name in _distributions_for_top_level(top_level, installed):
        read = installed.distribution(dist_name)
        package_root = packaged_spec_root(read.dist, top_level, read.recorded)
        if package_root is not None:
            with _installed_metadata_read():
                return parse_packaged_spec(package_root, read), package_root
    return None


def manifest_plugin_specs(manifest: Manifest, installed: InstalledPackages) -> dict[str, LocatedSpec]:
    """The located spec of every plugin a deployment of ``manifest`` loads, keyed by normalized distribution name.

    Each top-level package the deployment loads (:func:`_deployment_top_levels`: the manifest's
    module imports, its ``studio_plugins`` packages and the selected config provider) is mapped
    import-free to the spec its distribution packages and the directory holding it
    (:func:`_top_level_spec`); the spec is resolved once per top-level import package, so
    several modules of one plugin collapse onto its one distribution. A package that ships no
    spec (an operator-authored module, the built-in config provider) contributes nothing. A top-level package whose
    distribution the contract-compat check judges incompatible is not read: the component
    importer refuses that plugin with its compat reason before it loads, and a plugin built
    against another contract may package a spec this one cannot parse. ``installed`` is the
    :class:`~tai42_skeleton.marketplace.installed_packages.InstalledPackages` snapshot the
    caller took for this pass (boot's :func:`~tai42_skeleton.marketplace.compat.distribution_map`,
    migrate's read of :func:`~tai42_skeleton.marketplace.environments.current_builds.process_search_path`).
    """
    from tai42_skeleton.marketplace.compat import module_compat

    specs: dict[str, LocatedSpec] = {}
    for top_level in _deployment_top_levels(manifest):
        if module_compat(top_level, installed).status == "incompatible":
            logger.info(
                "plugin specs: %r belongs to a contract-incompatible plugin; its spec is not read — the plugin "
                "is refused when it loads",
                top_level,
            )
            continue
        located = _top_level_spec(top_level, installed)
        if located is None or located[0].package is None:
            continue
        specs.setdefault(_normalize_dist(located[0].package), located)
    return specs


@contextmanager
def _installed_metadata_read() -> Iterator[None]:
    """Raise a failed read of the installed distributions as a :class:`~tai42_kit.db.MigrationDiscoveryError`.

    An :class:`~tai42_skeleton.marketplace.installed_packages.InstalledMetadataError` (a
    metadata file that exists but breaks its standard, such as a ``direct_url.json`` that is
    not JSON) and an :class:`~tai42_skeleton.marketplace.installed_specs.InstalledSpecError` (a
    packaged spec that is unreadable, malformed, written for another contract, or doubled) stop
    discovery, and every door maps a discovery error to a clean failure naming the distribution.
    A server environment whose ``current`` build holds no distribution of its package
    (:class:`~tai42_skeleton.marketplace.errors.PluginsDirError`) stops it the same way.
    """
    from tai42_skeleton.marketplace.errors import PluginsDirError
    from tai42_skeleton.marketplace.installed_packages import InstalledMetadataError

    try:
        yield
    except (InstalledMetadataError, InstalledSpecError, PluginsDirError) as exc:
        raise MigrationDiscoveryError(str(exc)) from exc


def _persisted_manifest() -> Manifest | None:
    """The persisted manifest, read as boot reads it, or ``None`` when no manifest file exists.

    ``tai db migrate``/``status``/``doctor`` are manifest-optional: with no manifest file,
    ``read_manifest`` raises :class:`FileNotFoundError` and there is simply no manifest-loaded
    plugin — the only case read as absent. A manifest that exists but is unparseable YAML or a
    document :class:`~tai42_skeleton.manifest.Manifest` rejects is a loud
    :class:`~tai42_kit.db.MigrationDiscoveryError` naming the manifest, so the CLI maps it to a
    clean failure; any other fault propagates unwrapped.
    """
    import yaml

    from tai42_skeleton.config import ConfigManagerFactory
    from tai42_skeleton.config.file_manager import FileConfigManager
    from tai42_skeleton.manifest import Manifest

    config_manager = ConfigManagerFactory.create()
    manifest_path = config_manager.manifest_path if isinstance(config_manager, FileConfigManager) else None
    target = f"the configured manifest at {manifest_path}" if manifest_path else "the configured manifest"
    try:
        document = config_manager.read_manifest()
    except FileNotFoundError:
        return None
    except yaml.YAMLError as exc:
        raise MigrationDiscoveryError(f"{target} could not be parsed as YAML: {exc}") from exc
    try:
        return Manifest.model_validate(document)
    except ValidationError as exc:
        raise MigrationDiscoveryError(f"{target} is not a valid manifest: {exc}") from exc


def _discovered_plugin_specs() -> tuple[list[LocatedSpec], list[UnlocatablePackages]]:
    """The installed plugins' specs plus the specs of the plugins the persisted manifest loads.

    One read of the installed metadata on the process search path
    (:func:`~tai42_skeleton.marketplace.environments.current_builds.process_search_path`, read by
    :func:`~tai42_skeleton.marketplace.installed_packages.installed_packages`) serves both
    routes. The installed-spec walk
    (:func:`~tai42_skeleton.marketplace.installed_specs.installed_plugin_specs`) comes first and reads those
    distributions with each server package taken from its own environment
    (:func:`~tai42_skeleton.marketplace.environments.current_builds.current_server_distributions`)
    in place of a copy of the same name; each plugin the
    manifest route (:func:`manifest_plugin_specs`, the function the boot-time schema gate
    checks through) finds is added unless the scan already holds a spec declaring that
    distribution. A distribution a module the manifest loads maps to is located through that
    module, whether or not it packages a spec, so it is no longer unlocatable. So every chain
    the gate checks for this manifest is one migrate applies.
    """
    from tai42_skeleton.marketplace.environments.current_builds import (
        current_server_distributions,
        process_search_path,
    )
    from tai42_skeleton.marketplace.installed_packages import installed_packages, read_distribution

    with _installed_metadata_read():
        installed = installed_packages(process_search_path())
        reads = dict(installed.distributions)
        reads.update({name: read_distribution(dist) for name, dist in current_server_distributions().items()})
        specs, unlocatable = installed_plugin_specs(reads.values())
    manifest = _persisted_manifest()
    if manifest is None:
        return specs, unlocatable
    declared = {_normalize_dist(spec.package) for spec, _ in specs if spec.package is not None}
    from_manifest = {
        dist_key: located
        for dist_key, located in manifest_plugin_specs(manifest, installed).items()
        if dist_key not in declared
    }
    loaded = {
        _normalize_dist(dist_name)
        for top_level in _deployment_top_levels(manifest)
        for dist_name in installed.distributions_for(top_level)
    }
    return (
        [*specs, *from_manifest.values()],
        [item for item in unlocatable if _normalize_dist(item.distribution) not in loaded],
    )


def _resolve_chain_discovery(specs: Iterable[LocatedSpec]) -> MigrationChainDiscovery:
    """Map each spec's :func:`plugin_chain` outcome (migrator identity) to a discovery result.

    A :class:`SkippedChain` (DISTINCT from the ``None`` no-migrations outcome, so a caller reports
    WHICH declared chain did not run rather than silently dropping it) is logged and collected in
    ``skipped``; ``None`` is dropped; each :class:`MigrationEntry` is collected in ``entries``.
    """
    entries: list[MigrationEntry] = []
    skipped: list[SkippedChain] = []
    for spec, package_root in specs:
        outcome = plugin_chain(spec, settings_for=component_migrator_settings, package_root=package_root)
        if isinstance(outcome, SkippedChain):
            _log_chain_skip(outcome)
            skipped.append(outcome)
            continue
        if outcome is not None:
            entries.append(outcome)
    return MigrationChainDiscovery(entries=entries, skipped=skipped)


def discover_plugin_chains() -> MigrationChainDiscovery:
    """Discovery result for every installed plugin that declares a chain, one entry per distribution.

    Every distribution installed in this environment or in the plugin layer's current build, and
    each server package in its own current environment, that packages a ``tai-plugin.yml``
    declaring ``migrations``, whether or not a manifest loads it — the schema follows what is
    installed, so a plugin's tables exist before a manifest change loads it — plus every plugin
    the persisted manifest loads (:func:`_discovered_plugin_specs`). Empty when the skeleton
    database is not configured — with no database there is nowhere to migrate. A declared
    chain whose override binding is unset is carried in ``skipped``, and an installed
    distribution whose packages cannot be enumerated and the manifest does not load in
    ``unlocatable``; neither is silently dropped. Each plugin chain runs under its own
    component's bound migrator identity.
    """
    from tai42_kit.db import component_store_configured

    if not component_store_configured(SKELETON_COMPONENT):
        return MigrationChainDiscovery(entries=[], skipped=[])
    specs, unlocatable = _discovered_plugin_specs()
    resolved = _resolve_chain_discovery(specs)
    return MigrationChainDiscovery(entries=resolved.entries, skipped=resolved.skipped, unlocatable=unlocatable)


def installed_plugin_entry(distribution: str) -> MigrationEntry | None:
    """The runner entry for installed distribution ``distribution``'s chain, resolved import-free.

    The marketplace installer's resolution, after ``pip`` lands a plugin: the distribution is
    read from the environment that runs it — a server package from its own ``current``
    environment, anything else from the process search path (both read by
    :mod:`~tai42_skeleton.marketplace.environments.current_builds`) — and its packaged spec located
    and parsed (:func:`~tai42_skeleton.marketplace.installed_specs.distribution_spec`), exactly as
    ``tai db migrate`` finds it, so the folder the installer applies is the folder migrate applies
    and boot checks. ``None`` when the packaged spec declares no chain, or declares an override
    whose binding is unset (a skip logged as a visible warning). A distribution that is not
    installed, packages no spec, or is an editable install whose packages no metadata records, is a loud
    :class:`~tai42_kit.db.MigrationDiscoveryError` naming why.
    """
    from packaging.utils import canonicalize_name

    from tai42_skeleton.marketplace.environments.current_builds import (
        current_server_distributions,
        process_search_path,
    )

    with _installed_metadata_read():
        dist = current_server_distributions([distribution]).get(canonicalize_name(distribution))
    if dist is None:
        dist = next(iter(importlib.metadata.distributions(name=distribution, path=process_search_path())), None)
    if dist is None:
        raise MigrationDiscoveryError(
            f"distribution {distribution!r} is not installed; its migrations cannot be located"
        )
    from tai42_skeleton.marketplace.installed_packages import read_distribution

    with _installed_metadata_read():
        located = distribution_spec(read_distribution(dist))
    if isinstance(located, UnlocatablePackages):
        raise MigrationDiscoveryError(unlocatable_message(located))
    if located is None:
        raise MigrationDiscoveryError(
            f"distribution {distribution!r} packages no {PLUGIN_SPEC_FILENAME}; its migrations cannot be located"
        )
    entries = _resolve_chain_discovery([located]).entries
    return entries[0] if entries else None


def installed_plugin_entries() -> list[MigrationEntry]:
    """Runner entries for every installed plugin that declares a chain, dropping the skips."""
    return discover_plugin_chains().entries


def discover_all_migration_chains() -> MigrationChainDiscovery:
    """Discovery result for every chain this process is responsible for, each under its bound identity.

    The two skeleton-owned chains (the skeleton baseline and the ``states`` record store) are always
    present in ``entries`` — neither declares a ``migrations_component`` override, so neither skips —
    followed by every plugin chain :func:`discover_plugin_chains` finds; ``skipped`` carries every
    declared plugin chain whose override binding is unset and ``unlocatable`` every installed
    distribution whose packages cannot be enumerated. The skeleton chains are resolved BEFORE plugin discovery so an
    unresolvable skeleton migrator identity (an unconfigured or half-set-admin database) raises
    eagerly, before any installed distribution is read.
    """
    from tai42_skeleton.states.db import states_entry

    skeleton_chains = [skeleton_entry(), states_entry()]
    plugin = discover_plugin_chains()
    return MigrationChainDiscovery(
        entries=[*skeleton_chains, *plugin.entries],
        skipped=plugin.skipped,
        unlocatable=plugin.unlocatable,
    )


def all_migration_entries() -> list[MigrationEntry]:
    """Every chain this process is responsible for, each under its component's bound identity.

    The two skeleton-owned chains (the skeleton baseline and the ``states`` record store) plus every
    installed plugin chain.
    """
    return discover_all_migration_chains().entries
