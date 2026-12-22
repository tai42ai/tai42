"""Which host process an exec's argv spawns in the process-based fake sandbox.

An argv whose program is a bare ``python`` / ``python3`` runs under this interpreter, so the child is the server's own
Python, never a PATH-resolved one; every other argv spawns as given.
"""

from __future__ import annotations

import sys
from collections.abc import Sequence


def resolve_launch(argv: Sequence[str]) -> list[str]:
    """The host argv to spawn for ``argv``."""
    cmd = list(argv)
    if cmd and cmd[0] in {"python", "python3"}:
        return [sys.executable, *cmd[1:]]
    return cmd
