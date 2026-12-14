"""An engine that cannot remove its credential files at its end."""

from __future__ import annotations

from tai42_e2e_fixtures.scripted_engine.case import EngineCase
from tai42_e2e_fixtures.scripted_engine.engine import ScriptedEngine
from tai42_e2e_fixtures.scripted_engine.left_on_home import leave_irremovable_credentials
from tai42_e2e_fixtures.scripted_engine.start import start_engine


async def play(_engine: ScriptedEngine) -> None:
    """Stay up."""


if __name__ == "__main__":
    raise SystemExit(start_engine(EngineCase(play=play, before_listen=leave_irremovable_credentials)))
