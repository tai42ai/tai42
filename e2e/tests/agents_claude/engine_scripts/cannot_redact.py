"""An engine that owes the redaction of its transcript at its end, and fails it."""

from __future__ import annotations

from pathlib import Path

from tai42_e2e_fixtures.scripted_engine.case import EngineCase
from tai42_e2e_fixtures.scripted_engine.engine import ScriptedEngine
from tai42_e2e_fixtures.scripted_engine.left_on_home import leave_unwritable_transcript
from tai42_e2e_fixtures.scripted_engine.start import start_engine


def owe_redaction(home: Path) -> None:
    leave_unwritable_transcript(home)


async def play(_engine: ScriptedEngine) -> None:
    """Stay up."""


if __name__ == "__main__":
    raise SystemExit(start_engine(EngineCase(play=play, before_listen=owe_redaction)))
