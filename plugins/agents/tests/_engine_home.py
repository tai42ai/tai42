"""An engine home of a test's own, and the engine's processes on it, each ended with the test.

The home holds the engine's code as the session does, ``engine/``, beside ``engine_probe``: an entry whose
daemon is a small engine, told what to do by the ``options`` of its ``start`` frame. A home runs that entry,
or the engine's own.
"""

from __future__ import annotations

import fcntl
import os
import signal
import socket
import struct
import subprocess
import sys
import time
from dataclasses import replace
from importlib.resources import files
from pathlib import Path
from typing import Any

from tai42_agents.claude_code.engine.codec import write_down_frame
from tai42_agents.claude_code.engine.life import LOCK_NAME
from tai42_agents.claude_code.engine.protocol import StartFrame

ENGINE_ID = "life-1"
SDK_VERSION = "0.2.187"
OUTPUT_BYTES = 786432
DEADLINE_SECONDS = 30

_ENTRY = '''
import asyncio, os, subprocess, sys, time
from pathlib import Path
from engine import life, relay
from engine.delivery import Delivery
from engine.engine_socket import EngineSocket
from engine.protocol import EngineEvent, EventFrame, InterruptFrame, ShutdownFrame, ShutdownResultFrame, TakenFrame

HOME = Path()

# Told to end, it writes ``told``, and ends only where its argument is ``ends``.
CHILD = """
import os, signal, sys, time
def told(*_):
    open("told", "w").close()
    if sys.argv[1] == "ends":
        os._exit(0)
signal.signal(signal.SIGTERM, told)
print(flush=True)
while True:
    time.sleep(60)
"""


class Engine:
    def __init__(self, delivery):
        self.delivery = delivery
        self.ended = asyncio.get_running_loop().create_future()

    def open_turn(self):
        return None

    def acknowledged(self, acknowledged):
        pass

    def take(self, frame):
        if isinstance(frame, InterruptFrame):
            self.delivery.reply(TakenFrame(id=frame.id))
        elif isinstance(frame, ShutdownFrame):
            self.delivery.reply(ShutdownResultFrame(id=frame.id, ok=True))
            self.ended.set_result(None)
        else:
            raise RuntimeError("the engine broke")


def daemon(frame, listening):
    with open("pids", "a") as pids:
        pids.write(f"{os.getpid()}\\n")
    options = frame.options
    if "child" in options:
        child = subprocess.Popen([sys.executable, "-c", CHILD, options["child"]], stdout=subprocess.PIPE)
        child.stdout.readline()
        with open("pids", "a") as pids:
            pids.write(f"{child.pid}\\n")
    while options.get("until") and not Path(options["until"]).exists():
        time.sleep(0.01)
    if "refuses" in options:
        raise life.StartRefused(options["refuses"])
    if "raises" in options:
        raise RuntimeError(options["raises"])
    if "exits" in options:
        os._exit(1)

    async def run():
        delivery = Delivery(engine_id="life-1", max_body_bytes=frame.frame_max_bytes, workspace=HOME)
        engine = Engine(delivery)
        socket = EngineSocket(
            HOME, engine_id="life-1", sdk_version="0.2.187", delivery=delivery, handler=engine,
            close_timeout_seconds=frame.exec_timeout_seconds,
        )
        for text in options.get("events", []):
            event = EngineEvent(name="message", data={"text": text})
            delivery.send(lambda seq: EventFrame(seq=seq, turn=1, event=event))

        async def live():
            await engine.ended

        await life.live(HOME, frame, socket, live, listening)

    asyncio.run(run())


if __name__ == "__main__":
    if sys.argv[1] == "start":
        raise SystemExit(life.start(HOME, sys.stdin.buffer.read(), daemon))
    raise SystemExit(relay.relay(HOME))
'''


def start_frame(**options: Any) -> StartFrame:
    return StartFrame(
        options=options,
        frame_max_bytes=262144,
        scrub_transcript=False,
        log_tail_lines=3,
        lock_wait_interval_seconds=0.02,
        event_result_max_bytes=65536,
        turn_timeout_seconds=3600,
        exec_timeout_seconds=5,
        remote_control=None,
    )


def start_of(**members: Any) -> StartFrame:
    """A start with these members, whose commands have all the time a loaded host needs."""
    return replace(start_frame(), **{"exec_timeout_seconds": DEADLINE_SECONDS, **members})


class EngineHome:
    """The home at ``path``, and the processes started on it."""

    def __init__(self, path: Path, *, entry: str = "engine_probe") -> None:
        self.path = path
        self._entry = entry
        self._execs: list[subprocess.Popen[bytes]] = []
        code = path / "engine"
        code.mkdir()
        # Links, so that what these processes run is measured as the sources it is.
        for module in files("tai42_agents.claude_code").joinpath("engine").iterdir():
            if module.name.endswith(".py"):
                (code / module.name).symlink_to(str(module))
        (path / "engine_probe.py").write_text(_ENTRY)

    def run(self, *command: str, output_bytes: int | str = OUTPUT_BYTES) -> subprocess.Popen[bytes]:
        """Run the entry as the holder does, from the home, its stdio on pipes."""
        process = subprocess.Popen(
            [sys.executable, "-m", self._entry, *command],
            cwd=self.path,
            env={**os.environ, "TAI_AGENTS_CLAUDE_EXEC_OUTPUT_BYTES": str(output_bytes)},
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self._execs.append(process)
        return process

    def begin_start(self, stdin: bytes | None = None, **options: Any) -> subprocess.Popen[bytes]:
        """A start that has its frame and is not waited for."""
        process = self.run("start")
        assert process.stdin is not None
        process.stdin.write(write_down_frame(start_frame(**options)) if stdin is None else stdin)
        process.stdin.close()
        process.stdin = None
        return process

    def start(self, stdin: bytes | None = None, **options: Any) -> tuple[int, str]:
        """A start's exit status and stderr."""
        return ended(self.begin_start(stdin, **options))

    def pids(self) -> list[int]:
        """The daemons this home has had, and the children they started."""
        record = self.path / "pids"
        return [int(line) for line in record.read_text().split()] if record.exists() else []

    def wait_for_pids(self, count: int) -> list[int]:
        wait_until(lambda: len(self.pids()) >= count)
        return self.pids()

    def lock_is_free(self) -> bool:
        with (self.path / LOCK_NAME).open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
        return True

    def log(self) -> str:
        return (self.path / "engine.log").read_text()

    def withhold_the_sdk(self) -> None:
        """Have every import of the Agent SDK fail in the commands run from here on: the home is first on their path."""
        (self.path / "claude_agent_sdk.py").write_text("raise ImportError('the Agent SDK is withheld')\n")

    def end(self) -> None:
        """End every process started on the home."""
        for process in self._execs:
            process.kill()
            process.communicate()
        for pid in self.pids():
            kill(pid)
        if (self.path / LOCK_NAME).exists():
            wait_until(self.lock_is_free)


def start_daemon(home: EngineHome, stdin: bytes | None = None) -> None:
    """Start the engine's own daemon on ``home``, the working directory."""
    assert home.start(stdin) == (0, "")
    # The socket's peer is the process that listens: the daemon, which the home ends with the test.
    with socket.socket(socket.AF_UNIX) as peer:
        peer.connect("engine.sock")
        pid, _, _ = struct.unpack("3i", peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")))
    (home.path / "pids").write_text(f"{pid}\n")


def ended(process: subprocess.Popen[bytes]) -> tuple[int, str]:
    """The exit status and stderr of a process that ends by itself, its stdout empty."""
    stdout, stderr = process.communicate(timeout=DEADLINE_SECONDS)
    assert stdout == b""
    return process.returncode, stderr.decode()


def kill(pid: int) -> None:
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        return


def runs(pid: int) -> bool:
    """Whether the process runs: one that ended does not, whether or not it is reaped yet."""
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except FileNotFoundError:
        return False


def wait_until(condition: Any) -> None:
    deadline = time.monotonic() + DEADLINE_SECONDS
    while not condition():
        assert time.monotonic() < deadline, "the condition did not come"
        time.sleep(0.01)
