"""The exec that starts a case's engine: the engine's own start, with the case's life as its daemon."""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Callable
from functools import partial

from engine.life import start
from engine.protocol import StartFrame
from engine.tai_engine import ready_home

from tai42_e2e_fixtures.scripted_engine.case import EngineCase
from tai42_e2e_fixtures.scripted_engine.daemon import CaseLife
from tai42_e2e_fixtures.scripted_engine.owed_steps import scripted_redaction
from tai42_e2e_fixtures.scripted_engine.paths import ENGINE_HOME


def start_engine(case: EngineCase) -> int:
    """Start the engine that plays ``case``, or join the start another process is making; the process's exit code."""
    return start(ENGINE_HOME, sys.stdin.buffer.read(), partial(_run_daemon, case))


def _run_daemon(case: EngineCase, start_frame: StartFrame, listening: Callable[[], None]) -> None:
    """The daemon's life: the steps before the listen, then the case played."""
    ready_home(scripted_redaction(ENGINE_HOME, case.rewrite_transcript), case.workspace)
    case.before_listen(ENGINE_HOME)
    asyncio.run(_live(case, start_frame, listening))


async def _live(case: EngineCase, start_frame: StartFrame, listening: Callable[[], None]) -> None:
    await CaseLife(case, start_frame).live(listening)
