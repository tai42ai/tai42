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

Which chains a deployment's database setup turns on is one rule here
(:func:`platform_chains`, :func:`plugin_chain`), read by every door: the platform's own chain, or
a plugin's under its distribution name, is off while its bound database is not configured; a
``migrations_component`` chain is off while its binding is undeclared, and refused when the binding
names a database that is not configured. An off chain is left out and named, never silent. Each door
hands the rule its own ``store_configured`` beside its ``settings_for``.
"""

from __future__ import annotations

import importlib.resources
import importlib.util
import logging
import re
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from importlib.resources.abc import Traversable
from typing import TYPE_CHECKING

from tai42_contract.plugins import PluginSpec
from tai42_kit.db import (
    MigrationDiscoveryError,
    MigrationEntry,
    component_binding,
    component_binding_declared,
    component_migrator_settings,
    component_store_configured,
    database_password_env,
)

from tai42_skeleton.marketplace.installed_specs import (
    InstalledSpecError,
    LocatedSpec,
    UnlocatablePackages,
    UnlocatedPluginError,
    installed_plugin,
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


def _normalize_dist(name: str) -> str:
    """PEP 503 normalized distribution name.

    For matching across the hyphen / underscore / dot variants pip treats as one project.
    """
    return re.sub(r"[-_.]+", "-", name).lower()


@dataclass(frozen=True)
class SkippedChain:
    """A declared chain whose component is off: a valid state, so every door succeeds while naming it.

    ``unconfigured_database`` names the database the component is bound to when that database is
    not configured. ``None``, the chain is a ``migrations_component`` override whose
    ``TAI_DB_BINDING_*`` is undeclared: it is not applied anywhere, never under the
    default-database fallback. A DISTINCT surfaced outcome, never the silent ``None``
    no-migrations one.
    """

    component: str
    unconfigured_database: str | None = None


@dataclass(frozen=True)
class MigrationChainDiscovery:
    """The outcome of resolving migration chains: the entries to run, the skips, and the unlocatable installs.

    ``entries`` are the runnable chains; ``skipped`` are the declared chains whose
    component is off (surfaced, never silently dropped), so a caller can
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
    if skip.unconfigured_database is not None:
        return (
            f"the {skip.component!r} component is off — its database {skip.unconfigured_database!r} is not configured "
            f"({database_password_env(skip.unconfigured_database)} is not set), so its migration chain is not applied; "
            "configure the database to turn the component on and migrate its store to it."
        )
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


def log_chain_skips(log: logging.Logger, door: str, skipped: Iterable[SkippedChain]) -> None:
    """Name each skipped chain on ``log`` with the CLI's skip line, after the ``door`` that left it out.

    An undeclared override binding is a warning; a component with no database is information, a
    deployment that keeps no store being an ordinary one.
    """
    for skip in skipped:
        level = logging.WARNING if skip.unconfigured_database is None else logging.INFO
        log.log(level, "%s: %s", door, chain_skip_message(skip))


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
StoreConfigured = Callable[[str], bool]


def _bound_chain(
    component: str,
    migrations_dir: Traversable,
    *,
    settings_for: SettingsSelector,
    store_configured: StoreConfigured,
) -> MigrationEntry | SkippedChain:
    """The chain of a component that is on whenever the database it is bound to is configured."""
    if not store_configured(component):
        return SkippedChain(component, unconfigured_database=component_binding(component))
    return MigrationEntry(component=component, migrations_dir=migrations_dir, settings=settings_for(component))


def platform_chains(*, settings_for: SettingsSelector, store_configured: StoreConfigured) -> MigrationChainDiscovery:
    """The skeleton-owned chains, in order: the skeleton baseline, then the ``states`` record store."""
    from tai42_skeleton.states.db import STATES_COMPONENT, states_migrations_dir

    return _collect(
        _bound_chain(component, migrations_dir, settings_for=settings_for, store_configured=store_configured)
        for component, migrations_dir in (
            (SKELETON_COMPONENT, skeleton_migrations_dir()),
            (STATES_COMPONENT, states_migrations_dir()),
        )
    )


def plugin_chains(
    specs: Iterable[LocatedSpec], *, settings_for: SettingsSelector, store_configured: StoreConfigured
) -> MigrationChainDiscovery:
    """Each spec's :func:`plugin_chain` outcome, a plugin that declares no chain dropped."""
    return _collect(
        plugin_chain(spec, settings_for=settings_for, store_configured=store_configured, package_root=package_root)
        for spec, package_root in specs
    )


def _collect(outcomes: Iterable[MigrationEntry | SkippedChain | None]) -> MigrationChainDiscovery:
    """The runnable chains and the off ones of ``outcomes``, each in its order."""
    discovery = MigrationChainDiscovery(entries=[], skipped=[])
    for outcome in outcomes:
        if isinstance(outcome, SkippedChain):
            discovery.skipped.append(outcome)
        elif outcome is not None:
            discovery.entries.append(outcome)
    return discovery


def plugin_chain(
    spec: PluginSpec,
    *,
    settings_for: SettingsSelector,
    store_configured: StoreConfigured,
    package_root: Traversable,
) -> MigrationEntry | SkippedChain | None:
    """Resolve a plugin's declared chain to one of THREE distinct outcomes.

    An entry, a :class:`SkippedChain` (the component is off — surfaced, never a
    silent ``None``), or ``None`` when the plugin declares no chain.
    ``migrations_component`` (when set) names the database component the chain
    migrates instead of the distribution; it flows into BOTH the entry's ``component``
    history identity AND its ``settings`` connection — one without the other migrates
    the right identity into the wrong database. An override resolves ONLY while its
    binding is EXPLICITLY declared; unset, the chain is skipped rather than run under
    the default-database fallback, and bound to a database that is not configured it is
    refused by ``settings_for``, naming the missing setting. With no override the component
    is the distribution name, and the chain is skipped while its database is not configured.

    ``settings_for`` selects the connection identity for the component: the migrator
    identity for ``tai db migrate``, the runtime store identity for the boot gate. The
    component and directory are the same either way. ``store_configured`` says whether a
    component's bound database is configured.

    ``package_root`` is the plugin's import-package root, the directory holding its packaged
    spec; the package-relative ``migrations`` path resolves against it. ``tai db migrate``,
    the installer and the boot gate all pass it, so none imports the plugin and all resolve
    the same folder.
    """
    component = chain_component(spec)
    # ``chain_component`` names a component only when ``migrations`` and ``package`` are set.
    if component is None or spec.migrations is None or spec.package is None:
        return None
    migrations_dir = package_root.joinpath(*spec.migrations.split("/"))
    if spec.migrations_component is None:
        return _bound_chain(component, migrations_dir, settings_for=settings_for, store_configured=store_configured)
    if component_binding_declared(component) is None:
        return SkippedChain(component=component)
    return MigrationEntry(component=component, migrations_dir=migrations_dir, settings=settings_for(component))


def _deployment_top_levels(manifest: Manifest) -> list[str]:
    """Every top-level import package a deployment of ``manifest`` loads, each once, in first-seen order.

    The top-level package of each module the component importer loads
    (:func:`~tai42_skeleton.app.manifest_modules.manifest_modules_by_kind`), each package
    ``studio_plugins`` names (the Studio-plugin registry serves its dist from that package), and
    the config provider ``TAI_CONFIG_MODE`` selects
    (:func:`~tai42_skeleton.config.factory.provider_module`). The config provider is imported
    before any manifest is read, because the manifest is read through it; every other package
    here imports after the epoch build's preflight.
    """
    from tai42_skeleton.app.manifest_modules import manifest_modules_by_kind
    from tai42_skeleton.config.config_mode import config_mode
    from tai42_skeleton.config.factory import provider_module

    loaded = [module for modules in manifest_modules_by_kind(manifest).values() for module in modules]
    modules = [*loaded, *manifest.studio_plugins, provider_module(config_mode())]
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
    that packages ``<top_level>/tai-plugin.yml`` (:func:`packaged_spec_root`) has that file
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
    :class:`~tai42_kit.db.MigrationDiscoveryError` naming the manifest, its refused fields and
    their rules, never a value an ``!ENV`` marker gave, so the CLI maps it to a clean failure;
    any other fault propagates unwrapped.
    """
    from tai42_skeleton.config import ConfigManagerFactory
    from tai42_skeleton.manifest.refusals import InvalidManifestError, read_configured_manifest

    config_manager = ConfigManagerFactory.create()
    try:
        return read_configured_manifest(config_manager)
    except FileNotFoundError:
        return None
    except InvalidManifestError as exc:
        raise MigrationDiscoveryError(str(exc)) from None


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


def _migrator_chains(specs: Iterable[LocatedSpec]) -> MigrationChainDiscovery:
    """:func:`plugin_chains` on the migrator identity, each off chain logged."""
    chains = plugin_chains(specs, settings_for=component_migrator_settings, store_configured=component_store_configured)
    log_chain_skips(logger, "db migrate", chains.skipped)
    return chains


def discover_plugin_chains() -> MigrationChainDiscovery:
    """Discovery result for every installed plugin that declares a chain, one entry per distribution.

    Every distribution installed in this environment or in the plugin layer's current build, and
    each server package in its own current environment, that packages a ``tai-plugin.yml``
    declaring ``migrations``, whether or not a manifest loads it — the schema follows what is
    installed, so a plugin's tables exist before a manifest change loads it — plus every plugin
    the persisted manifest loads (:func:`_discovered_plugin_specs`), whether or not the platform's
    own database is configured. A declared
    chain whose component is off is carried in ``skipped``, and an installed
    distribution whose packages cannot be enumerated and the manifest does not load in
    ``unlocatable``; neither is silently dropped. Each plugin chain runs under its own
    component's bound migrator identity.
    """
    specs, unlocatable = _discovered_plugin_specs()
    resolved = _migrator_chains(specs)
    return MigrationChainDiscovery(entries=resolved.entries, skipped=resolved.skipped, unlocatable=unlocatable)


def installed_plugin_entry(distribution: str) -> MigrationEntry | None:
    """The runner entry for installed distribution ``distribution``'s chain, resolved import-free.

    The marketplace installer's resolution, after ``pip`` lands a plugin: the distribution is
    read from the environment that runs it — a server package from its own ``current``
    environment, anything else from the process search path
    (:func:`~tai42_skeleton.marketplace.installed_specs.installed_plugin`) — and
    its packaged spec located and parsed, exactly as
    ``tai db migrate`` finds it, so the folder the installer applies is the folder migrate applies
    and boot checks. ``None`` when the packaged spec declares no chain, or declares one whose
    component is off (a skip logged as a visible line). A distribution whose spec cannot be
    located (:class:`~tai42_skeleton.marketplace.installed_specs.UnlocatedPluginError`) is a loud
    :class:`~tai42_kit.db.MigrationDiscoveryError` naming why.
    """
    with _installed_metadata_read():
        try:
            plugin = installed_plugin(distribution)
        except UnlocatedPluginError as exc:
            raise MigrationDiscoveryError(f"{exc}; its migrations cannot be located") from exc
    entries = _migrator_chains([(plugin.spec, plugin.root)]).entries
    return entries[0] if entries else None


def installed_plugin_entries() -> list[MigrationEntry]:
    """Runner entries for every installed plugin that declares a chain, dropping the skips."""
    return discover_plugin_chains().entries


def discover_all_migration_chains() -> MigrationChainDiscovery:
    """Discovery result for every chain this process is responsible for, each under its bound identity.

    The two skeleton-owned chains (:func:`platform_chains`), followed by every plugin chain
    :func:`discover_plugin_chains` finds; ``skipped`` carries every chain whose component is off
    and ``unlocatable`` every installed distribution whose packages cannot be enumerated. The
    skeleton chains are resolved BEFORE plugin discovery so an unresolvable skeleton migrator
    identity (a half-set admin) raises eagerly, before any installed distribution is read.
    """
    platform = platform_chains(settings_for=component_migrator_settings, store_configured=component_store_configured)
    log_chain_skips(logger, "db migrate", platform.skipped)
    plugin = discover_plugin_chains()
    return MigrationChainDiscovery(
        entries=[*platform.entries, *plugin.entries],
        skipped=[*platform.skipped, *plugin.skipped],
        unlocatable=plugin.unlocatable,
    )


def all_migration_entries() -> list[MigrationEntry]:
    """Every chain this process is responsible for, each under its component's bound identity.

    The two skeleton-owned chains (the skeleton baseline and the ``states`` record store) plus every
    installed plugin chain.
    """
    return discover_all_migration_chains().entries
