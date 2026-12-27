"""A process a served worker started holds nothing of the server: it stops and its port is free.

A driver process serves a minimal ASGI factory on uvloop under each of uvicorn's supervisors.
Each worker starts a child in a session of its own, as a stdio MCP server is started, before
it serves. The server is then stopped with the children still alive: it must exit, and its
port must bind.
"""

from __future__ import annotations

import contextlib
import os
import re
import signal
import socket
import subprocess
import sys
from pathlib import Path

import pytest
from tai42_kit.time_testing import WAIT_TIMEOUT_S, condition_holds_within_bound_blocking

_APP_MODULE = """
import asyncio
import sys

from tai42_skeleton.cli.inherited_descriptors import keep_descriptors_from_children


def create():
    keep_descriptors_from_children()

    async def app(scope, receive, send):
        assert scope["type"] == "lifespan"
        await receive()
        child = await asyncio.create_subprocess_exec(
            sys.executable, "-c", "import time; time.sleep(600)", start_new_session=True
        )
        print(f"started child [{child.pid}]", flush=True)
        await send({"type": "lifespan.startup.complete"})
        await receive()
        await send({"type": "lifespan.shutdown.complete"})

    return app
"""

_DRIVER = """
import sys

from uvicorn import Config

from tai42_skeleton.cli.worker_supervisor import run_workers

if __name__ == "__main__":
    sock = Config("child_starting_app:create", host="127.0.0.1", port=0).bind_socket()
    run_workers(
        "child_starting_app:create",
        sock=sock,
        workers=2,
        reload=sys.argv[1] == "reload",
        factory=True,
        loop="uvloop",
        lifespan="on",
    )
"""

_PORT = re.compile(r"Uvicorn running on http://127\.0\.0\.1:(\d+)")
_CHILD = re.compile(r"started child \[(\d+)\]")


@pytest.mark.parametrize(("supervisor", "workers"), [("workers", 2), ("reload", 1)])
def test_a_child_a_worker_started_holds_nothing_of_the_server(tmp_path: Path, supervisor: str, workers: int) -> None:
    (tmp_path / "child_starting_app.py").write_text(_APP_MODULE)
    driver = tmp_path / "driver.py"
    driver.write_text(_DRIVER)
    log = tmp_path / "serve.log"
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(tmp_path), os.environ.get("PYTHONPATH", "")])}

    with log.open("wb") as sink:
        proc = subprocess.Popen(
            [sys.executable, str(driver), supervisor],
            cwd=tmp_path,
            env=env,
            stdout=sink,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    try:
        assert condition_holds_within_bound_blocking(
            lambda: log.read_text().count("Application startup complete.") == workers
        ), log.read_text()
        proc.terminate()
        proc.wait(timeout=WAIT_TIMEOUT_S)

        text = log.read_text()
        started = _PORT.search(text)
        assert started, text
        children = [int(pid) for pid in _CHILD.findall(text)]
        assert len(children) == workers, text
        for pid in children:
            os.kill(pid, 0)
        with socket.socket() as again:
            again.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            again.bind(("127.0.0.1", int(started.group(1))))
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=WAIT_TIMEOUT_S)
        for pid in _CHILD.findall(log.read_text()):
            with contextlib.suppress(ProcessLookupError):
                os.kill(int(pid), signal.SIGKILL)
