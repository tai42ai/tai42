"""Run a uvicorn app in a background thread of the pytest process.

The LLM stub and the net fixtures are harness infrastructure, not the system
under test, so they live in-process on allocated ports rather than as spawned
processes or compose services."""

from __future__ import annotations

import threading
from typing import Any, Literal

import uvicorn

from tai42_e2e.spawning import KEEP_ALIVE_SECONDS
from tai42_e2e.waiting import wait_for


class ThreadedServer:
    """A uvicorn server bound to an ASGI app, started/stopped from a thread; ``lifespan`` says whether uvicorn runs
    the app's lifespan, ``start_deadline`` how long a start may take."""

    def __init__(
        self,
        app: Any,
        host: str,
        port: int,
        *,
        lifespan: Literal["on", "off"] = "off",
        start_deadline: float = 10.0,
    ) -> None:
        config = uvicorn.Config(
            app,
            host=host,
            port=port,
            log_level="warning",
            lifespan=lifespan,
            timeout_keep_alive=KEEP_ALIVE_SECONDS,
        )
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(target=self._server.run, daemon=True)
        self._start_deadline = start_deadline
        self.host = host
        self.port = port

    def start(self) -> None:
        self._thread.start()
        wait_for(
            lambda: self._server.started or not self._thread.is_alive(),
            deadline=self._start_deadline,
            message=f"threaded server never started on {self.host}:{self.port}",
        )
        if not self._server.started:
            raise RuntimeError(f"threaded server on {self.host}:{self.port} exited before it started")

    def stop(self) -> None:
        self._server.should_exit = True
        self._thread.join(timeout=10.0)

    def __enter__(self) -> ThreadedServer:
        self.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop()
