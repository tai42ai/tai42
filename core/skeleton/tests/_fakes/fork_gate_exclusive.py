"""The fork gate held exclusively, as a module re-import holds it, on a helper thread."""

from __future__ import annotations

import asyncio
import threading

from tai42_kit.fork_gate import fork_gate
from tai42_kit.time_testing import WAIT_TIMEOUT_S, park_until_blocking, poll_until_blocking


class ExclusiveForkGateHolder:
    """The fork gate held exclusively on a helper thread from :meth:`hold` until :meth:`release`."""

    def __init__(self) -> None:
        self._start = threading.Event()
        self._held = threading.Event()
        self._release = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        if not self._start.wait(WAIT_TIMEOUT_S):
            return
        with fork_gate.exclusive(timeout=WAIT_TIMEOUT_S):
            self._held.set()
            park_until_blocking(self._release)

    async def hold(self) -> None:
        self._start.set()
        assert await asyncio.to_thread(self._held.wait, WAIT_TIMEOUT_S)

    def release(self) -> None:
        self._release.set()

    def end(self) -> None:
        self._start.set()
        self._release.set()
        poll_until_blocking(lambda: not self._thread.is_alive())
