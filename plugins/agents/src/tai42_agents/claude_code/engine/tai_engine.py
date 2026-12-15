"""The engine inside the sandbox session: ``python3 -m engine.tai_engine <command>``, run from the engine's home.

``start`` brings a daemon up on the home, ``attach`` is a relay to it, and ``settle`` pays what an ended one
left owed. The directory of this module has no ``__init__.py``: it is run inside the session, and is no module
of the server's, which holds no Agent SDK.

Each command is a process of its own, and loading the Agent SDK takes it longer than all it does besides: a
command that needs the SDK imports what uses it as it runs.
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Final

from .delivery import SpillRemovalError, remove_left_spills
from .life import StartRefused, start
from .protocol import FrameError, StartFrame
from .relay import relay
from .shutdown import settle

#: The working directory of every command; relative, since the kernel bounds the length of a socket's path.
_ENGINE_HOME: Final = Path()
_WORKSPACE: Final = Path("/workspace")

_USAGE: Final = "usage: python3 -m engine.tai_engine start|attach|settle"


def _redact_owed() -> FrameError | None:
    """Redact the kept store where that is owed; with no placed value recorded, it never is."""
    return None


def _run_daemon(start_frame: StartFrame, listening: Callable[[], None]) -> None:
    from .composition import run_engine

    # Here alone: an engine that failed may leave a holder still reading its last frames.
    try:
        remove_left_spills(_WORKSPACE)
    except SpillRemovalError as failure:
        raise StartRefused(
            f"the engine cannot start until what an ended engine spilled is removed: {failure}; "
            "removing that path from the workspace lets it start"
        ) from failure
    asyncio.run(
        run_engine(start_frame, listening, engine_home=_ENGINE_HOME, workspace=_WORKSPACE, redact_owed=_redact_owed)
    )


def main(arguments: Sequence[str]) -> int:
    """Run the command of ``arguments``, and return the process's exit status."""
    match arguments:
        case ["start"]:
            return start(_ENGINE_HOME, sys.stdin.buffer.read(), _run_daemon)
        case ["attach"]:
            return relay(_ENGINE_HOME)
        case ["settle"]:
            return settle(_ENGINE_HOME, _redact_owed)
        case _:
            sys.stderr.write(f"{_USAGE}\n")
            return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
