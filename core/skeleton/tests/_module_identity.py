"""Keep a test from leaving the next one on its worker a missing module of the platform.

A boot drops the cached modules of every manifest row, the routers among them, before it imports the
first. A test whose boot fails partway leaves the rest dropped, and a later test that imports one
imports it with no app bound; :func:`preserved_own_modules` puts them back.
"""

from __future__ import annotations

import sys
from collections.abc import Iterator
from contextlib import contextmanager

from tai42_skeleton.app.cached_modules import CachedModules

_OWN = "tai42_skeleton."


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
