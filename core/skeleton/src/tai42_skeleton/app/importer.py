"""Pop-and-reimport of a manifest-named package.

FORK INVARIANT (canonical statement in ``tai42_kit.fork_gate``): while this runs, no
child may be FORKED and no in-process job may RUN. Each ``import_module`` below holds
that module's ``importlib`` per-module lock for the span of its body, and ``importlib``
registers no ``os.register_at_fork`` handler — a child forked here inherits the held lock
with an owner thread that does not exist post-fork and blocks forever on the same import;
an in-process job imports against the half-torn ``sys.modules`` this leaves behind.

Every RELOAD door reaches this through ``reload_gate.run(..., reimports=True)`` (every
``reload_config`` and the settings-profile apply's build), which holds
``tai42_kit.fork_gate``'s exclusive side for the whole body. The other side is held by the backend worker: a
forking backend installs the gate's fork guard (``ForkGate.guard_forks``), which holds a
job span across every fork of the process but one the reload's own work makes (its body,
and the tasks it starts from ``ForkGate.rebuild_context``), and a pool
that runs jobs in the worker process holds a job span for each whole job.

BOOT is exempt and reaches this un-gated. That is safe by sequencing, not by luck: every
backend's consuming runtime starts through ``ManagedBackend`` (``tai42_kit.backend.base``),
which awaits ``lifecycle.wait_until_ready()`` in ``_await_ready`` before it runs the
runtime's body, so the boot import pass has finished before any job runs or any child is
spawned.

A forking consumer installs that same guard. One gap is known and accepted:

* a host-registered ``@tai42_app.admin.tool_reloader`` runs through ``run_tool_reload``,
  which is NOT reload-gated. The built-in preset reloader imports nothing, but a consumer
  reloader that re-imports would reach this un-gated and would need the exclusive side of
  its own accord.
"""

import importlib
import importlib.util
import logging
import os
import pkgutil
import sys
from collections.abc import Collection, Iterable

logger = logging.getLogger(__name__)


def _discover_all_modules(root_pkg_name: str) -> set[str]:
    spec = importlib.util.find_spec(root_pkg_name)
    if not spec:
        raise ImportError(f"Cannot find module {root_pkg_name}")

    names = {root_pkg_name}
    search_locations = spec.submodule_search_locations
    if not search_locations:
        return names

    # Enumerate submodule names WITHOUT importing them: ``pkgutil.iter_modules``
    # only lists a directory's modules, whereas ``walk_packages`` imports each
    # subpackage to obtain its ``__path__`` and recurse. Subpackage search paths
    # are instead built from the filesystem, so discovery imports nothing and the
    # caller's pop+reimport step is the sole import of each module (an ``__init__``
    # side effect runs exactly once per start()).
    stack: list[tuple[list[str], str]] = [(list(search_locations), root_pkg_name)]
    while stack:
        paths, prefix = stack.pop()
        for module_info in pkgutil.iter_modules(paths):
            full_name = f"{prefix}.{module_info.name}"
            names.add(full_name)
            if module_info.ispkg:
                stack.append(([os.path.join(p, module_info.name) for p in paths], full_name))
    return names


def _stable_cycle_fallback(nodes: set[str]) -> list[str]:
    return sorted(nodes, key=lambda n: (n.count("."), n))


def _within(name: str, modules: Collection[str]) -> bool:
    return any(name == module or name.startswith(f"{module}.") for module in modules)


def import_or_reload_package(
    root_pkg_name: str | None,
    extra_modules: Iterable[str] = (),
    *,
    modules_left_out: Collection[str] = (),
) -> list[str]:
    """Import (or force-reload) the ``root_pkg_name`` package tree plus ``extra_modules``.

    The managed package and its route-registering sibling modules are dropped from ``sys.modules``
    and re-imported in a stable dependency order, under the caller's active mount binding.
    Each of ``modules_left_out`` that does not hold ``root_pkg_name``, with its submodules, is
    neither dropped nor imported by the walk.
    Returns the names re-imported. A manifest-named module that cannot be found or imported aborts
    loudly; a stale ``extra_modules`` entry that no longer resolves is dropped with a log line.
    """
    if not root_pkg_name:
        return []

    importlib.invalidate_caches()
    left_out = [module for module in modules_left_out if not _within(root_pkg_name, (module,))]

    # A manifest-named package that cannot be found is corrupt configuration:
    # the discovery failure propagates and aborts startup loudly rather than
    # booting a server silently missing its modules.
    managed = {name for name in _discover_all_modules(root_pkg_name) if not _within(name, left_out)}

    # ``extra_modules`` are the route-registering SIBLING module(s) of a bound plugin:
    # its manifest leaf imports them for the ``@custom_route`` side-effect, so re-importing
    # the leaf alone leaves them cached and their decorators never re-fire. Pop+reimport
    # them alongside the leaf — under the caller's active binding — so their routes
    # re-register into the staged epoch. A stale extra (a plugin update renamed its
    # module) that no longer resolves is dropped: the leaf's own import pulls the current
    # module, and the epoch-build audit fails loudly if a route still went missing.
    extras: set[str] = set()
    for name in extra_modules:
        if name in managed or _within(name, left_out):
            continue
        # ``find_spec`` short-circuits to ``sys.modules[name].__spec__`` when the module
        # is still cached, so a sibling whose file the update removed resolves against its
        # stale in-memory spec and dodges the staleness check. Drop the module from the
        # cache first — the ``invalidate_caches`` above has already refreshed the finders —
        # so resolution runs against the filesystem. Popping a dead module is correct
        # hygiene, and a resolving extra is popped again below as a managed member.
        sys.modules.pop(name, None)
        if importlib.util.find_spec(name) is None:
            # A stale route-sibling of ``root_pkg_name``: notable but expected across a
            # plugin update, so log the drop rather than pass it silently.
            logger.info("dropping stale route-sibling extra %s of %s: no longer resolves", name, root_pkg_name)
            continue
        extras.add(name)
    managed |= extras

    # Remove all managed modules from sys.modules
    for name in managed:
        sys.modules.pop(name, None)

    # Re-import all in a stable order; imports will handle dependencies automatically
    order = _stable_cycle_fallback(managed)
    reloaded = []
    for name in order:
        try:
            importlib.import_module(name)
            reloaded.append(name)
        except ImportError as e:
            # A manifest-named module that fails to import is corrupt
            # configuration — abort startup loudly, naming the module.
            raise ImportError(f"Failed to import module {name}: {e}") from e
    return reloaded
