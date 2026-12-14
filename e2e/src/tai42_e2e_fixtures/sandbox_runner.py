"""Which host process an exec's argv spawns in the process-based fake sandbox.

``SANDBOX_FAKE_EXEC_ROUTES`` routes an argv to a script that stands in for a program the sandbox's
image would hold: a JSON object from an argv prefix, its words written as a shell line, to the path
of the Python script that runs in its place. The script runs under this interpreter with the words
after the prefix as its arguments; of two prefixes an argv starts with, the longer routes it. The
setting is read from the server's environment, never from an exec's.

An argv no route takes whose program is a bare ``python`` / ``python3`` runs under this interpreter,
so the child is the server's own Python, never a PATH-resolved one; every other argv spawns as given.
"""

from __future__ import annotations

import json
import os
import shlex
import sys
from collections.abc import Sequence

from tai42_contract.sandbox import SandboxError

#: The setting that maps an argv prefix to the script that runs in its place.
EXEC_ROUTES_SETTING = "SANDBOX_FAKE_EXEC_ROUTES"


def _exec_routes() -> list[tuple[list[str], str]]:
    """The routes the setting holds, each prefix's words beside its script; none where it is unset."""
    raw = os.environ.get(EXEC_ROUTES_SETTING)
    if raw is None:
        return []
    try:
        routes = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SandboxError(f"{EXEC_ROUTES_SETTING} is not JSON: {exc}") from exc
    if not isinstance(routes, dict):
        raise SandboxError(f"{EXEC_ROUTES_SETTING} is not a JSON object from an argv prefix to a script")
    parsed: list[tuple[list[str], str]] = []
    for prefix, script in routes.items():
        try:
            words = shlex.split(prefix)
        except ValueError as exc:
            raise SandboxError(f"{EXEC_ROUTES_SETTING} holds the prefix {prefix!r}, no shell line: {exc}") from exc
        if not words:
            raise SandboxError(f"{EXEC_ROUTES_SETTING} holds a prefix with no words")
        if not isinstance(script, str) or not script:
            raise SandboxError(f"{EXEC_ROUTES_SETTING} names no script for the prefix {prefix!r}")
        parsed.append((words, script))
    return parsed


def _routed_launch(cmd: list[str]) -> list[str] | None:
    """The script that runs in ``cmd``'s place, with its arguments, or ``None`` where no route takes it."""
    matching = [(words, script) for words, script in _exec_routes() if cmd[: len(words)] == words]
    if not matching:
        return None
    words, script = max(matching, key=lambda route: len(route[0]))
    return [sys.executable, script, *cmd[len(words) :]]


def resolve_launch(argv: Sequence[str]) -> list[str]:
    """The host argv to spawn for ``argv``."""
    cmd = list(argv)
    routed = _routed_launch(cmd)
    if routed is not None:
        return routed
    if cmd and cmd[0] in {"python", "python3"}:
        return [sys.executable, *cmd[1:]]
    return cmd
