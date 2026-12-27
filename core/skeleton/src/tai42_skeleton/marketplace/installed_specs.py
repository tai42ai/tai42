"""The installed-spec walk: the ``tai-plugin.yml`` every installed distribution packages, read import-free.

Every distribution it is given is read from its installed metadata, never imported: one that
packages ``<top_level>/tai-plugin.yml`` yields its parsed spec and the directory holding it (the
import-package root its package-relative paths resolve against). An editable install served by an
import hook records its packages in no installed metadata, so whether it packages a spec cannot be
read without importing it: it is named as an :class:`UnlocatablePackages`, never dropped.
"""

from __future__ import annotations

import importlib.metadata
import importlib.util
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from importlib.machinery import NamespaceLoader
from importlib.resources.abc import Traversable
from importlib.resources.readers import NamespaceReader
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import ValidationError
from tai42_contract.plugins import PluginSpec
from tai42_kit.plugins import PLUGIN_SPEC_FILENAME, PluginSpecLoadError, parse_plugin_spec

from tai42_skeleton.marketplace.errors import MarketplaceError

if TYPE_CHECKING:
    from tai42_skeleton.marketplace.installed_packages import InstalledDistribution

# A parsed plugin spec and the directory its packaged ``tai-plugin.yml`` is installed in.
LocatedSpec = tuple[PluginSpec, Traversable]


class InstalledSpecError(MarketplaceError):
    """A packaged plugin spec that is unreadable, malformed, written for another contract, or doubled."""


class UnlocatedPluginError(MarketplaceError):
    """An installed plugin's packaged spec cannot be located; the message names why.

    Its distribution is installed nowhere it runs, is an editable install whose packages no
    installed metadata records, packages no spec, or has metadata that does not read.
    """


@dataclass(frozen=True)
class InstalledPlugin:
    """An installed plugin's distribution, read import-free, with the spec it packages and the directory holding it."""

    read: InstalledDistribution
    spec: PluginSpec
    root: Traversable


@dataclass(frozen=True)
class UnlocatablePackages:
    """An installed distribution whose packages no installed metadata records, so its spec cannot be read.

    An editable install served by an import hook
    (:func:`~tai42_skeleton.marketplace.installed_packages.hook_served_editable`) lists its packages in
    no installed file.
    """

    distribution: str


def unlocatable_fact(item: UnlocatablePackages) -> str:
    """The fact of an unlocatable distribution, for each consumer to word its own consequence beside."""
    return (
        f"distribution {item.distribution!r} is an editable install served by an import hook; its packages "
        "are recorded in no installed metadata"
    )


def located_package_root(top_level: str) -> Traversable | None:
    """The top-level package's directory as its loader serves it, when a ``tai-plugin.yml`` is there; else ``None``.

    ``importlib.util.find_spec`` on a top-level name runs the import finders only — it never
    executes the package. The package's files are then read through its loader's resource
    reader (``get_resource_reader``, the protocol :mod:`importlib.resources` reads a package
    through), so a package served from a source tree, a namespace package and a package a
    finder serves from a virtual tree (meson-python's editable loader) are read alike.
    A namespace package's spec carries no loader until its import attaches the namespace
    loader, so its reader is built here as that loader builds it, from the portions that are
    directories, and the answer is the same before and after the import; a namespace none of
    whose portions the reader reads (a finder's sentinel or virtual location) packages nothing.
    A reader is read through its ``files()`` whatever its class, as :mod:`importlib.resources`
    reads it; one of the superseded protocol, with no ``files()``, serves nothing here.
    ``None`` when nothing serves the name, it is a single-file module, its loader serves no
    resources, or no spec is packaged there.
    """
    module_spec = importlib.util.find_spec(top_level)
    if module_spec is None or module_spec.submodule_search_locations is None:
        return None
    loader = module_spec.loader
    if loader is None or isinstance(loader, NamespaceLoader):
        try:
            reader: object = NamespaceReader(module_spec.submodule_search_locations)
        except (FileNotFoundError, ValueError):
            return None
    else:
        get_reader = getattr(loader, "get_resource_reader", None)
        reader = get_reader(module_spec.name) if get_reader is not None else None
    files = getattr(reader, "files", None)
    if files is None:
        return None
    root: Traversable = files()
    return root if root.joinpath(PLUGIN_SPEC_FILENAME).is_file() else None


def packaged_spec_root(
    dist: importlib.metadata.Distribution, top_level: str, recorded: Sequence[importlib.metadata.PackagePath]
) -> Traversable | None:
    """The directory holding the ``<top_level>/tai-plugin.yml`` ``dist`` packages, or ``None``; never imported.

    ``recorded`` is ``dist``'s
    :func:`~tai42_skeleton.marketplace.installed_packages.recorded_files`. A regular install
    records its package files, so the spec is located off that record; a distribution
    recording files under ``top_level`` but no spec there (a dependency, or one portion of a
    shared namespace package) yields ``None``. An editable install records none of its
    package files, so its spec is located where the import system serves the package
    (:func:`located_package_root`).
    """
    package_files = [file for file in recorded if file.parts[:1] == (top_level,)]
    if not package_files:
        return located_package_root(top_level)
    for file in package_files:
        if file.name == PLUGIN_SPEC_FILENAME and file.parts[:-1] == (top_level,):
            return Path(str(dist.locate_file(file))).parent
    return None


def parse_packaged_spec(package_root: Traversable, read: InstalledDistribution) -> PluginSpec:
    """The ``PluginSpec`` packaged in ``package_root`` by the installed distribution ``read``.

    A spec that cannot be read or is malformed is a loud :class:`InstalledSpecError` naming the
    distribution and the file. When ``read`` declares a ``tai42-contract`` range the running
    contract is outside (:func:`~tai42_skeleton.marketplace.compat.distribution_compat`), a spec
    this contract cannot parse is written for that other contract, so the error names the declared
    range and the running version as the reason instead of the parse fault.
    """
    from tai42_skeleton.marketplace.compat import distribution_compat

    spec_file = package_root.joinpath(PLUGIN_SPEC_FILENAME)
    try:
        data = spec_file.read_bytes()
    except OSError as exc:
        raise InstalledSpecError(
            f"invalid plugin spec packaged in distribution {read.name!r} at {spec_file}: {exc}"
        ) from exc
    try:
        return parse_plugin_spec(data, source=str(spec_file))
    except (PluginSpecLoadError, ValidationError) as exc:
        verdict = distribution_compat(read)
        if verdict.status == "incompatible":
            raise InstalledSpecError(
                f"the plugin spec packaged in distribution {read.name!r} at {spec_file} is written for another "
                f"contract and cannot be read: {verdict.reason}"
            ) from exc
        raise InstalledSpecError(
            f"invalid plugin spec packaged in distribution {read.name!r} at {spec_file}: {exc}"
        ) from exc


def distribution_spec(read: InstalledDistribution) -> LocatedSpec | UnlocatablePackages | None:
    """The spec an installed distribution packages and the directory holding it, read import-free.

    ``read`` is the distribution's
    :func:`~tai42_skeleton.marketplace.installed_packages.read_distribution`. Each top-level
    package it provides (editable source roots included) is checked for a packaged
    ``<top_level>/tai-plugin.yml`` (:func:`packaged_spec_root`). ``None`` when it packages
    none (a dependency). An editable install served by an import hook records no package to
    check, so it is an :class:`UnlocatablePackages`. Several packaged specs, or a malformed
    one, is a loud :class:`InstalledSpecError` naming the distribution.
    """
    from tai42_skeleton.marketplace.installed_packages import hook_served_editable

    dist = read.dist
    if hook_served_editable(dist, read.recorded):
        return UnlocatablePackages(distribution=read.name)
    roots = list(
        {
            str(root): root
            for top_level in read.top_levels
            if (root := packaged_spec_root(dist, top_level, read.recorded)) is not None
        }.values()
    )
    if not roots:
        return None
    if len(roots) > 1:
        raise InstalledSpecError(
            f"distribution {read.name!r} packages several {PLUGIN_SPEC_FILENAME} files: "
            f"{sorted(str(root.joinpath(PLUGIN_SPEC_FILENAME)) for root in roots)}"
        )
    return parse_packaged_spec(roots[0], read), roots[0]


def installed_plugin(package: str) -> InstalledPlugin:
    """The installed distribution ``package`` where it runs and the spec it packages, read import-free.

    The distribution is read from the environment that runs it
    (:func:`~tai42_skeleton.marketplace.environments.current_builds.installed_distribution`) and
    its packaged spec located (:func:`distribution_spec`). One that cannot be located raises
    :class:`UnlocatedPluginError` naming why; a malformed or doubled spec raises
    :class:`InstalledSpecError`.
    """
    from tai42_skeleton.marketplace.environments.current_builds import installed_distribution
    from tai42_skeleton.marketplace.installed_packages import InstalledMetadataError, read_distribution

    try:
        dist = installed_distribution(package)
        if dist is None:
            raise UnlocatedPluginError(f"distribution {package!r} is not installed")
        read = read_distribution(dist)
        located = distribution_spec(read)
    except InstalledMetadataError as exc:
        raise UnlocatedPluginError(str(exc)) from exc
    if isinstance(located, UnlocatablePackages):
        raise UnlocatedPluginError(unlocatable_fact(located))
    if located is None:
        raise UnlocatedPluginError(f"distribution {package!r} packages no {PLUGIN_SPEC_FILENAME}")
    spec, root = located
    return InstalledPlugin(read=read, spec=spec, root=root)


def installed_plugin_specs(
    reads: Iterable[InstalledDistribution],
) -> tuple[list[LocatedSpec], list[UnlocatablePackages]]:
    """The spec and import-package root of every distribution in ``reads`` that packages a ``tai-plugin.yml``.

    Every distribution is read from its metadata, never imported (:func:`distribution_spec`).
    Returned with every distribution whose packages could not be enumerated.
    """
    found: list[LocatedSpec] = []
    unlocatable: list[UnlocatablePackages] = []
    for read in reads:
        located = distribution_spec(read)
        if isinstance(located, UnlocatablePackages):
            unlocatable.append(located)
        elif located is not None:
            found.append(located)
    return found, unlocatable
