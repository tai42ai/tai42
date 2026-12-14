"""An engine that answers its shutdown, a step of it failed, and never ends."""

from __future__ import annotations

import asyncio
import contextlib

from tai42_e2e_fixtures.scripted_engine.case import EngineCase
from tai42_e2e_fixtures.scripted_engine.engine import ScriptedEngine
from tai42_e2e_fixtures.scripted_engine.start import start_engine
from tai42_e2e_fixtures.scripted_engine.wire import error_codes, protocol


async def play(engine: ScriptedEngine) -> None:
    with contextlib.suppress(asyncio.CancelledError):
        await asyncio.Event().wait()
    code = error_codes.ErrorCode.CREDENTIAL_REMOVAL_FAILED
    engine.answer_shutdown([protocol.FrameError(code=code, message="PermissionError: not permitted at creds/acme")])
    await asyncio.Event().wait()


if __name__ == "__main__":
    raise SystemExit(start_engine(EngineCase(play=play)))
