"""Keep a test from leaving the next one on its worker an orphaned or a missing module of the platform.

The states package's submodules stay canonical so the feature gate never reads an orphan. The gate
resolves its check THROUGH the parent package at call time —
``from tai42_skeleton.states import service as _pkg; _pkg.states_store_configured()`` — so a config
reload's rebound package and a test's package-alias double both drive it. A handful of suites
exercise the app's reload path by popping a module out of ``sys.modules`` and re-importing it (which
rebinds the parent package's attribute to a FRESH module object), sometimes restoring the
``sys.modules`` entry to the original by hand afterwards. That can leave ``tai42_skeleton.states``'s
``service`` attribute — or the ``sys.modules`` entry — pointing at the orphaned re-import, whose
``states_store_configured`` was bound under another test's patch. The orphan then answers the gate
for an unrelated later test.

Restoring the state package's own submodules (``service``, ``db``, ``store``) to the canonical module
objects captured at import — in both ``sys.modules`` and the parent-package attribute — removes any
such orphan before each test. It is scoped to these three names, which are always submodules (never
re-exported callables), so it cannot disturb a re-exported name that merely shares a submodule's
spelling in some other package.

A boot drops the cached modules of every manifest row, the routers among them, before it imports the
first. A test whose boot fails partway leaves the rest dropped, and a later test that imports one
imports it with no app bound; :func:`preserved_own_modules` puts them back.
"""

from __future__ import annotations

import sys
from collections.abc import Iterator
from contextlib import contextmanager
from types import ModuleType

import tai42_skeleton.states as _states
import tai42_skeleton.states.db as _states_db
import tai42_skeleton.states.service as _states_service
import tai42_skeleton.states.store as _states_store
from tai42_skeleton.app.cached_modules import CachedModules

_OWN = "tai42_skeleton."

# The canonical state-package submodules, captured at import (session start, before any test runs).
_CANONICAL: dict[str, ModuleType] = {
    "db": _states_db,
    "service": _states_service,
    "store": _states_store,
}


def restore_states_module_identity() -> None:
    """Point ``tai42_skeleton.states.{db,service,store}`` (sys.modules entry and parent attribute)
    back at the canonical module objects. A no-op when they already match (the normal case)."""
    for name, module in _CANONICAL.items():
        full = f"tai42_skeleton.states.{name}"
        if sys.modules.get(full) is not module:
            sys.modules[full] = module
        if getattr(_states, name, None) is not module:
            setattr(_states, name, module)


@contextmanager
def preserved_own_modules() -> Iterator[None]:
    """Put the platform's own cached modules back when the block exits with one of them dropped."""
    found = CachedModules.taken()
    own = CachedModules(
        {name: module for name, module in found.modules.items() if name.startswith(_OWN)},
        {name: held for name, held in found.attributes.items() if name.startswith(_OWN)},
    )
    try:
        yield
    finally:
        if own.modules.keys() - sys.modules.keys():
            own.put_back()
