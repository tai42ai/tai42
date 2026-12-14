"""An engine whose daemon lives and never listens, so its start lasts until it is ended."""

from __future__ import annotations

import signal
from pathlib import Path

from tai42_e2e_fixtures.scripted_engine.case import EngineCase
from tai42_e2e_fixtures.scripted_engine.engine import ScriptedEngine
from tai42_e2e_fixtures.scripted_engine.start import start_engine


def hang(_home: Path) -> None:
    while True:
        signal.pause()


async def play(_engine: ScriptedEngine) -> None:
    raise AssertionError("a daemon that never listens is played")


if __name__ == "__main__":
    raise SystemExit(start_engine(EngineCase(play=play, before_listen=hang)))
