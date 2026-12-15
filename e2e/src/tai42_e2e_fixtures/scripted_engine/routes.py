"""The route that puts the scripted engine in the daemon's place."""

from __future__ import annotations

import shlex
from pathlib import Path

from engine.commands import ENGINE_COMMAND, Command


def exec_routes(case_script: Path) -> dict[str, str]:
    """The value of ``SANDBOX_FAKE_EXEC_ROUTES``, as an object, that plays the case ``case_script`` starts.

    The engine's other commands are no daemon's: they take no route, and run the engine's own code.
    """
    return {shlex.join([*ENGINE_COMMAND, Command.START]): str(case_script)}
