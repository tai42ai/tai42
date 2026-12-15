"""An engine that, at the first shutdown on its home, asks for a turn of its own and ends that shutdown only once a
``released`` file is on its home; an engine of a later life on the home ends at its shutdown.

The ask is written down as one line of ``asked`` once its ``engine_turn`` is sent; its answer is never awaited.
"""

from __future__ import annotations

import asyncio
import contextlib
import json

from tai42_e2e.waiting import wait_for_async
from tai42_e2e_fixtures.scripted_engine.case import EngineCase
from tai42_e2e_fixtures.scripted_engine.engine import ScriptedEngine
from tai42_e2e_fixtures.scripted_engine.start import start_engine


async def play(engine: ScriptedEngine) -> None:
    with contextlib.suppress(asyncio.CancelledError):
        await asyncio.Event().wait()
    asked = engine.home / "asked"
    if asked.exists():
        return
    # Started eagerly: the ``engine_turn`` is sent before the ask is written down.
    asking = asyncio.Task(engine.open_turn("channel"), loop=asyncio.get_running_loop(), eager_start=True)
    with asked.open("a", encoding="utf-8") as lines:
        print(json.dumps({"engine_id": engine.engine_id}), file=lines)

    async def released() -> bool:
        return (engine.home / "released").exists()

    # Past the holder's bound on the shutdown's command, nothing waits on the release.
    deadline = engine.start.exec_timeout_seconds
    await wait_for_async(released, deadline=deadline, interval=0.02, message="the shutdown was never released")
    asking.cancel()


if __name__ == "__main__":
    raise SystemExit(start_engine(EngineCase(play=play)))
