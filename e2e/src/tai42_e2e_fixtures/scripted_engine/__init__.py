"""A scripted stand-in for the engine the ``claude_code`` kind runs inside its sandbox session.

It stands in for the part of the engine that runs Claude Code alone, with no vendor SDK and no network:
what the engine does of the holder's frames. The start, its lock, its socket, its delivery, its shutdown,
the relay and the one-shot commands are the engine's own code. What the engine does in a case is the
case's own script, a Python file that plays a ``ScriptedEngine``::

    from tai42_e2e_fixtures.scripted_engine.case import EngineCase
    from tai42_e2e_fixtures.scripted_engine.engine import ScriptedEngine
    from tai42_e2e_fixtures.scripted_engine.start import start_engine

    async def play(engine: ScriptedEngine) -> None:
        turn = await engine.next_turn()
        engine.send_event(turn.turn, "message.final", {"text": "done"})
        engine.send_figures(turn.turn, input_tokens=1, output_tokens=2, cost_usd=0.5)
        await engine.end_turn(turn.turn)

    if __name__ == "__main__":
        raise SystemExit(start_engine(EngineCase(play=play)))

The fake sandbox runs the script in the place of the engine's start through ``SANDBOX_FAKE_EXEC_ROUTES``,
whose value ``routes.exec_routes`` gives, so a case is chosen by its script's path.
"""

from __future__ import annotations

import sys
from importlib.machinery import ModuleSpec
from importlib.util import find_spec, module_from_spec
from pathlib import Path


def _reach_engine_code() -> None:
    """Make the installed engine code importable as the package ``engine``, the name it runs under in a session.

    Importing it by its installed name would run the kind's own package, which needs a bound app.
    """
    installed = find_spec("tai42_agents")
    if installed is None or not installed.submodule_search_locations:
        raise ModuleNotFoundError("tai42-agents is not installed: the scripted engine has no protocol to speak")
    package = ModuleSpec("engine", None, is_package=True)
    package.submodule_search_locations = [
        str(Path(location, "claude_code", "engine")) for location in installed.submodule_search_locations
    ]
    sys.modules["engine"] = module_from_spec(package)


# Before any module of this package, each of which imports from ``engine``.
if "engine" not in sys.modules:
    _reach_engine_code()
