"""The exec that starts a case's engine."""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Callable
from functools import partial

from engine.codec import read_down_frame
from engine.protocol import StartFrame

from tai42_e2e_fixtures.scripted_engine.case import EngineCase
from tai42_e2e_fixtures.scripted_engine.daemon import Daemon
from tai42_e2e_fixtures.scripted_engine.launch import start_daemon
from tai42_e2e_fixtures.scripted_engine.owed_steps import pay_at_start, pay_owed_steps
from tai42_e2e_fixtures.scripted_engine.paths import ENGINE_HOME


def start_engine(case: EngineCase) -> int:
    """Start the engine that plays ``case``, or join the start another process is making; the exec's exit code."""
    start = asyncio.run(_read_start(sys.stdin.buffer.read()))

    def before_listen() -> None:
        pay_at_start(ENGINE_HOME, case.rewrite_transcript)
        case.before_listen(ENGINE_HOME)

    return start_daemon(
        ENGINE_HOME,
        lock_wait_interval_seconds=start.lock_wait_interval_seconds,
        before_listen=before_listen,
        live=partial(_live, case, start),
    )


async def _read_start(data: bytes) -> StartFrame:
    stream = asyncio.StreamReader()
    stream.feed_data(data)
    stream.feed_eof()
    frame = await read_down_frame(stream)
    if not isinstance(frame, StartFrame):
        raise TypeError(f"a start reads a start frame, not {frame!r}")
    return frame


async def _live(case: EngineCase, start: StartFrame, listening: Callable[[], None]) -> int:
    daemon = Daemon(home=ENGINE_HOME, start=start, sdk_version=case.sdk_version, workspace=case.workspace)
    owed = partial(pay_owed_steps, ENGINE_HOME, case.rewrite_transcript)
    return await daemon.live(case.play, listening=listening, owed=owed)
