"""Making the current plugin environments visible to this process.

:func:`activate_plugins_dir` runs before every manifest import (every boot and reload). It
declares the kit's stdio launch provider, which returns the console scripts every server
directory's ``current`` build declares for its own package, at each launch, so a server package
installed while this process runs is found without a new declaration. A server directory the
install store does not name holds no ``current`` once an operation dropped it: the uninstall or
update that removes a server package withdraws its ``current`` before the row goes, and every
later operation on a packaged plugin withdraws any other (:mod:`.change`). An install that
stopped between its swap and its row write leaves one, which the next process start refuses
(:mod:`.verify`).

It puts the layer's site directories, through the ``current`` symlink, at the end of
``sys.path`` with :func:`site.addsitedir` (which runs their ``.pth`` files) when the build
``current`` names differs from the one this process last activated; on such a change it first
drops from ``sys.modules`` every module loaded from the layer, so a plugin and its
dependencies re-import together from the new build. A top-level package with a compiled module,
or one the image provides a part of, stays loaded whole until this process restarts: a compiled
module loads once in a process, and half a package reloaded holds two copies of its types.

A config build given up puts the activation it changed back (:func:`restore_layer_activation`), so
the generation that goes on serving imports from the layer build it was built from.
"""

from __future__ import annotations

import importlib
import importlib.machinery
import logging
import os
import site
import sys
from collections import defaultdict
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType

from tai42_kit.transport import declare_stdio_launch

from tai42_skeleton.marketplace.environments.console_scripts import server_script_owners
from tai42_skeleton.marketplace.environments.layout import current_layer_site_dirs, current_server_dirs, layer_dir
from tai42_skeleton.marketplace.environments.settings import configured_plugins_dir

logger = logging.getLogger(__name__)


class _Activation:
    """The layer build this process last put on ``sys.path``, by its resolved directory."""

    target: str | None = None


_ACTIVE = _Activation()


def exposed_server_commands() -> Mapping[str, str]:
    """Each console script a server package in use declares, mapped to its ``current/bin`` path.

    The server packages in use are those with a ``current`` build
    (:func:`.layout.current_server_dirs`), and only each package's own scripts count
    (:func:`.console_scripts.server_script_owners`): a build's interpreter and its
    dependencies' scripts are not exposed. A ``current`` without its
    package's distribution, or one script name two server packages declare, raises
    :class:`~tai42_skeleton.marketplace.errors.PluginsDirError`.
    """
    plugins_dir = configured_plugins_dir()
    if plugins_dir is None:
        return {}
    packages = [environment.root.name for environment in current_server_dirs(plugins_dir)]
    return {name: str(owner.path) for name, owner in server_script_owners(plugins_dir, packages).items()}


def activate_plugins_dir() -> None:
    """Declare the server command provider and put the layer's current build on ``sys.path`` when it changed."""
    declare_stdio_launch(exposed_server_commands)
    plugins_dir = configured_plugins_dir()
    if plugins_dir is None:
        return
    environment = layer_dir(plugins_dir)
    target = os.path.realpath(environment.current) if environment.current.exists() else None
    if target == _ACTIVE.target:
        return
    if _ACTIVE.target is not None:
        dropped = drop_layer_modules(environment.root)
        logger.info("plugin layer changed: dropped %d modules loaded from the previous build", dropped.count)
        if dropped.kept:
            kept = ", ".join(f"{package} ({why})" for package, why in sorted(dropped.kept.items()))
            logger.warning("plugin layer changed: kept loaded until this process restarts: %s", kept)
    for site_dir in current_layer_site_dirs(plugins_dir):
        site.addsitedir(str(site_dir))
    importlib.invalidate_caches()
    _ACTIVE.target = target
    logger.info("plugin layer activated: %s", target)


@dataclass(frozen=True)
class LayerActivation:
    """The layer build this process has activated and the modules cached beside it, as they stand."""

    target: str | None
    modules: Mapping[str, ModuleType]


def layer_activation() -> LayerActivation:
    """The activated layer build and the cached modules, for :func:`restore_layer_activation` to put back."""
    return LayerActivation(_ACTIVE.target, dict(sys.modules))


def restore_layer_activation(before: LayerActivation) -> None:
    """Make the activated layer build and the layer's cached modules ``before``'s again where another was activated.

    A package :func:`drop_layer_modules` keeps loaded was kept by the activation too. ``sys.path`` is
    not touched: the layer's site directories are on it through the ``current`` symlink, the same
    strings for every build.
    """
    plugins_dir = configured_plugins_dir()
    if plugins_dir is None or _ACTIVE.target == before.target:
        return
    root = layer_dir(plugins_dir).root
    drop_layer_modules(root)
    sys.modules.update(
        {name: before.modules[name] for name, under in _modules_by_place(before.modules, root.resolve()) if any(under)}
    )
    importlib.invalidate_caches()
    _ACTIVE.target = before.target
    logger.info("plugin layer activation put back: %s", before.target)


@dataclass(frozen=True)
class DroppedModules:
    """How many layer modules left ``sys.modules``, and why each top-level package kept loaded was kept."""

    count: int
    kept: Mapping[str, str]


def _module_paths(module: object) -> list[str]:
    spec = getattr(module, "__spec__", None)
    if spec is None:
        return []
    paths = [spec.origin] if spec.has_location and spec.origin else []
    return paths + list(spec.submodule_search_locations or ())


def _is_compiled(module: object) -> bool:
    spec = getattr(module, "__spec__", None)
    return spec is not None and isinstance(spec.loader, importlib.machinery.ExtensionFileLoader)


def drop_layer_modules(layer_root: Path) -> DroppedModules:
    """Remove from ``sys.modules`` every module whose file or package directory lies under ``layer_root``.

    Paths are compared resolved, so a module loaded through the ``current`` symlink and one
    loaded from a build directory are both the layer's. A top-level package stays loaded whole
    when one of its loaded layer modules is compiled, or one of its loaded modules has a path
    outside ``layer_root``.
    """
    root = layer_root.resolve()
    layer_modules: defaultdict[str, list[str]] = defaultdict(list)
    kept: dict[str, str] = {}
    for name, under in _modules_by_place(sys.modules, root):
        package = name.partition(".")[0]
        if any(under):
            layer_modules[package].append(name)
            if _is_compiled(sys.modules[name]):
                kept[package] = "it has compiled modules"
        if not all(under):
            kept.setdefault(package, "the image also provides it")
    count = 0
    for package, names in layer_modules.items():
        if package in kept:
            continue
        for name in names:
            del sys.modules[name]
        count += len(names)
    return DroppedModules(count=count, kept={package: kept[package] for package in layer_modules if package in kept})


def _modules_by_place(modules: Mapping[str, ModuleType], root: Path) -> Iterator[tuple[str, list[bool]]]:
    """The name of each of ``modules``, with whether each of its paths lies under the resolved ``root``."""
    for name, module in list(modules.items()):
        yield name, [_under(Path(path), root) for path in _module_paths(module)]


def _under(path: Path, root: Path) -> bool:
    resolved = path.resolve()
    return resolved == root or root in resolved.parents
