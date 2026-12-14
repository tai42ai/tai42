"""The routes that put the scripted engine in the daemon's place."""

from __future__ import annotations

from pathlib import Path
from typing import Final

from engine.commands import Command

_PROGRAM: Final = "python3 -m engine.tai_engine"


def exec_routes(case_script: Path) -> dict[str, str]:
    """The value of ``SANDBOX_FAKE_EXEC_ROUTES``, as an object, that plays the case ``case_script`` starts.

    The engine's other commands are no daemon's: they take no route, and run the engine's own code.
    """
    return {
        f"{_PROGRAM} {Command.START}": str(case_script),
        f"{_PROGRAM} {Command.ATTACH}": str(Path(__file__).with_name("attach.py")),
    }
