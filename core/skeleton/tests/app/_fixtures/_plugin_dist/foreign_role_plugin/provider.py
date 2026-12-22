"""The non-route lifecycle leaf: records a marker at import, mounts no route.

Imported under NO mount binding by the package walk (its role never mounts a route),
so it imports cleanly without touching ``mount_base()``.
"""

from __future__ import annotations

REGISTERED = False


def _register() -> None:
    global REGISTERED
    REGISTERED = True


_register()
