"""The registration of every operation of this package into the registry, at boot and on a reload."""

import importlib
import pkgutil
import sys
from collections.abc import Iterable, Iterator
from pathlib import Path

import tai42_skeleton.operations as _package
from tai42_skeleton.operations.decorator import OPERATION_ATTR
from tai42_skeleton.operations.registry import OperationMetadata, operation_registry

# The modules of this package declaring no ``@operation``; every other one is a leaf. NEVER
# reloaded: a reload would mint a new ``operation_registry`` and orphan the singleton, or
# re-mint a helper's exported types under the still-cached leaves that closed over them.
_INFRA_MODULES = frozenset(
    {
        "adapter",
        "decorator",
        "definition_door",
        "errors",
        "listing_failure",
        "projection",
        "registration",
        "registry",
        "reload_notes",
        "_authority",
        "_broadcast",
        "_marketplace_errors",
    }
)


def _modules_beneath(folders: Iterable[str], package: str) -> Iterator[str]:
    """The name of every module in ``folders``, the folders of ``package``, and of every one beneath them."""
    for folder in folders:
        for info in pkgutil.iter_modules([folder], f"{package}."):
            yield info.name
            if info.ispkg:
                yield from _modules_beneath([str(Path(folder, info.name.rpartition(".")[2]))], info.name)


def operation_leaf_modules() -> list[str]:
    """The fully-qualified name of every operation-declaration leaf module, and of every module beneath a leaf package.

    Discovered dynamically from the package directory, so a new operations leaf
    module is discovered automatically — a new declaration file can never be
    silently dropped from re-registration for want of a hand-maintained list.
    """
    infra = {f"{_package.__name__}.{name}" for name in _INFRA_MODULES}
    return sorted(name for name in _modules_beneath(_package.__path__, _package.__name__) if name not in infra)


# The leaf operations captured from the FIRST re-import — the STABLE in-memory
# source every later reload repopulates the cleared registry from. The leaf modules
# in this package are static (a deployed process never gains or edits one across an
# in-process reload), and the metadata objects are exactly the records the still-cached
# leaf functions carry as ``__operation__``, so re-adding them makes the registry hold
# the record a router's ``register_operation_route`` decorates and the projection reads.
_leaf_snapshot: list[OperationMetadata] | None = None


def _loaded_leaf_operations(leaf_names: list[str]) -> Iterator[OperationMetadata]:
    """Every operation record the currently-loaded leaf modules declare.

    Scans each leaf module for functions carrying the stamped ``__operation__`` record,
    de-duplicated by identity so a re-exported declaration is yielded once. Reads the
    records off the modules already in ``sys.modules``, so no module is popped or re-imported.
    """
    leaf_set = set(leaf_names)
    seen: set[int] = set()
    for name, module in list(sys.modules.items()):
        if module is None or name not in leaf_set:
            continue
        for value in vars(module).values():
            metadata = getattr(value, OPERATION_ATTR, None)
            if isinstance(metadata, OperationMetadata) and id(metadata) not in seen:
                seen.add(id(metadata))
                yield metadata


def reregister_operations() -> list[str]:
    """Repopulate the cleared ``operation_registry`` with this package's leaf operations.

    Returns the leaf module names imported on the FIRST call (empty on every later call).

    The registry is process-global and a decorator fires exactly once per interpreter,
    so a plain re-import of a router that merely ``from operations.<domain> import <op>``
    never re-registers a leaf that stayed cached in ``sys.modules`` — and the reload
    path clears the registry, so without this the surface would project nothing.

    The FIRST call imports each leaf so its ``@operation`` decorators have fired at least
    once (a leaf not yet loaded — the production boot order, where the routers pull the
    leaves in only later — registers on this first import), then re-registers every record
    the loaded leaf tree carries as ``__operation__`` and snapshots them. A leaf is
    imported in place, NEVER popped and re-imported: popping would mint a new module
    generation and orphan every reference an already-loaded leaf handed out, splitting the
    operation record a caller holds from the one the registry serves. Every LATER call
    re-adds that snapshot without touching ``sys.modules``: the leaf modules are static
    across the process and the snapshot records are the SAME objects the cached leaf
    functions carry, so the routers re-attach their route templates to the very records
    now back in the registry. Keeping the reload off the import machinery's blocking I/O
    also keeps its yields from letting a reload's synchronous re-import interleave with the
    concurrently-running worker-bus subscription task. A leaf import that fails on the first
    call propagates loudly.
    Runs after ``operation_registry.clear()`` and before the routers re-attach their
    route templates, so the registered metadata is the record the routes decorate and the
    projection reads.
    """
    global _leaf_snapshot

    if _leaf_snapshot is not None:
        for metadata in _leaf_snapshot:
            operation_registry.register(metadata)
        return []

    leaves = operation_leaf_modules()
    for module in leaves:
        # Ensure the leaf is loaded so its decorators have fired. An already-loaded leaf
        # is left at its live generation — the (cached) import is a no-op — so no caller's
        # reference to it is orphaned; its records are restored below instead.
        importlib.import_module(module)

    # Re-register every operation the loaded leaves declare. The import above already
    # registered a leaf it first-loaded; a leaf loaded before this call did not re-fire on
    # its cached import, so its records are (re-)registered here. Registering a record
    # already present is idempotent — the same object under the same name.
    for metadata in _loaded_leaf_operations(leaves):
        operation_registry.register(metadata)

    # Snapshot the write-target generation just populated: this first-and-only pass runs at
    # boot, before any staged build opens a pending generation, so the write-target is the
    # committed map here — but reading it through the staged accessor keeps the snapshot the
    # very records just registered rather than a prior committed generation.
    _leaf_snapshot = operation_registry.all_staged()
    return list(leaves)
