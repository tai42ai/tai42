"""An engine that holds credentials and a transcript it owes the redaction of, and never ends nor answers a shutdown."""

from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path

from tai42_e2e_fixtures.scripted_engine.case import EngineCase
from tai42_e2e_fixtures.scripted_engine.engine import ScriptedEngine
from tai42_e2e_fixtures.scripted_engine.left_on_home import leave_credentials, leave_placed_values
from tai42_e2e_fixtures.scripted_engine.start import start_engine


def hold_secrets(home: Path) -> None:
    leave_credentials(home)
    leave_placed_values(home)


async def play(_engine: ScriptedEngine) -> None:
    with contextlib.suppress(asyncio.CancelledError):
        await asyncio.Event().wait()
    await asyncio.Event().wait()


if __name__ == "__main__":
    raise SystemExit(start_engine(EngineCase(play=play, before_listen=hold_secrets)))
