"""An engine that redacts the transcript where that is owed, and writes down that it did."""

from __future__ import annotations

from pathlib import Path

from tai42_e2e_fixtures.scripted_engine.case import EngineCase
from tai42_e2e_fixtures.scripted_engine.engine import ScriptedEngine
from tai42_e2e_fixtures.scripted_engine.start import start_engine


def redact(home: Path) -> None:
    (home / "redacted").touch()


async def play(_engine: ScriptedEngine) -> None:
    """Stay up."""


if __name__ == "__main__":
    raise SystemExit(start_engine(EngineCase(play=play, rewrite_transcript=redact)))
