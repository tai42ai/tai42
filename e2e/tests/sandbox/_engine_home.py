"""A home for the scripted engine under a directory of the test's own, and a holder's relays over it.

Each command is spawned as the fake sandbox spawns an exec of the engine's program: the start routed to the
case's script, every other command the engine's own code on the home, in the engine's home, under an
environment of its own.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
from pathlib import Path

import pytest
from tai42_contract.sandbox import SandboxExecHandle
from tai42_kit.sandbox import ExecDeadline, HostExecHandle, HostProcess

from tai42_e2e.waiting import wait_for_async
from tai42_e2e_fixtures.sandbox_compute_processes import COMPUTE_VARIABLE, end_compute_processes
from tai42_e2e_fixtures.sandbox_runner import EXEC_ROUTES_SETTING, resolve_launch
from tai42_e2e_fixtures.scripted_engine.home_lock import engine_lives
from tai42_e2e_fixtures.scripted_engine.routes import exec_routes
from tai42_e2e_fixtures.scripted_engine.wire import codec, commands, protocol

#: The body bound and the relay's output bound, unless a test sets its own.
FRAME_MAX_BYTES = 4096
OUTPUT_MAX_BYTES = 65536

# Every daemon writes its process down, so a test can kill it. A case's text defines ``play``, and
# ``CASE``, the members it sets beside it.
_PRELUDE = """\
import asyncio, os, signal
from pathlib import Path
from tai42_e2e_fixtures.scripted_engine.case import EngineCase
from tai42_e2e_fixtures.scripted_engine.start import start_engine
from tai42_e2e_fixtures.scripted_engine.wire import protocol

CASE = {}

async def play(engine):
    pass

"""
_ENTRY = """

def before_listen(home):
    with (home / "daemons").open("a") as daemons:
        print(os.getpid(), file=daemons)
    CASE.get("before_listen", lambda home: None)(home)

if __name__ == "__main__":
    workspace = Path(os.environ["HOME"]).parent / "workspace"
    members = {"play": play, "workspace": workspace, **CASE, "before_listen": before_listen}
    raise SystemExit(start_engine(EngineCase(**members)))
"""


def start_frame(*, frame_max_bytes: int = FRAME_MAX_BYTES) -> protocol.StartFrame:
    """The frame a start reads."""
    return protocol.StartFrame(
        options={"model": "acme"},
        frame_max_bytes=frame_max_bytes,
        scrub_transcript=False,
        log_tail_lines=20,
        lock_wait_interval_seconds=0.02,
        event_result_max_bytes=1024,
        turn_timeout_seconds=60,
        exec_timeout_seconds=60,
        remote_control=None,
    )


def turn_frame(turn: int, *, frame_id: str | None = None) -> protocol.TurnFrame:
    """A turn of one text."""
    text = protocol.TurnInput(text="hello", attachments=[])
    return protocol.TurnFrame(id=frame_id or f"turn-{turn}", turn=turn, input=text, reach=[])


def start_input(frame: protocol.StartFrame | None = None) -> bytes:
    """What a start reads on its stdin."""
    return codec.write_down_frame(frame or start_frame())


def write_case(script: Path, case: str) -> None:
    """Write the script that plays ``case``, the text of a script's own part."""
    script.write_text(_PRELUDE + case + _ENTRY, encoding="utf-8")


# Every command runs where the kind's own package cannot be imported, as in a session.
_REFUSE_THE_KIND = """\
import sys

class RefuseTheKind:
    def find_spec(self, name, path=None, target=None):
        if name == "tai42_agents.claude_code":
            raise ImportError("the kind's package is imported")

sys.meta_path.insert(0, RefuseTheKind())
"""


class Relay:
    """One relay the holder started, and the frames it carries."""

    def __init__(self, process: asyncio.subprocess.Process, workspace: Path) -> None:
        assert process.stdin is not None
        assert process.stdout is not None
        self.process = process
        self.stdin = process.stdin
        self.stdout = process.stdout
        self._workspace = workspace
        self.hello: protocol.HelloFrame | None = None

    async def read(self) -> protocol.UpFrame | None:
        """The next frame, or ``None`` once the relay has ended."""

        async def fetch(path: str) -> bytes:
            return (self._workspace / path).read_bytes()

        async with asyncio.timeout(20):
            return await codec.read_up_frame(self.stdout, max_body_bytes=FRAME_MAX_BYTES, fetch=fetch)

    async def read_a[F](self, kind: type[F]) -> F:
        """The next frame, which is one of ``kind``."""
        frame = await self.read()
        assert isinstance(frame, kind), frame
        return frame

    async def send(self, *frames: protocol.DownFrame) -> None:
        """Send the frames."""
        for frame in frames:
            self.stdin.write(codec.write_down_frame(frame))
        await self.stdin.drain()

    async def ack(self, *seqs: int) -> None:
        """Acknowledge the frames of these ``seq``."""
        await self.send(*(protocol.AckFrame(seq=seq) for seq in seqs))

    async def ended(self) -> tuple[int, str]:
        """The relay's exit code and what it wrote on its stderr, once it ended with no further frame."""
        assert await self.read() is None
        assert self.process.stderr is not None
        async with asyncio.timeout(20):
            stderr = await self.process.stderr.read()
            return await self.process.wait(), stderr.decode()


class EngineHome:
    """The engine's home of one session, and the case played on it."""

    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self._root = root
        self._monkeypatch = monkeypatch
        self._processes: list[asyncio.subprocess.Process] = []
        self._handles: list[HostExecHandle] = []
        self.path = root / "home" / ".tai42"
        self.path.mkdir(parents=True)
        self.workspace = root / "workspace"
        self.workspace.mkdir()
        self._site = root / "site"
        self._site.mkdir()
        (self._site / "sitecustomize.py").write_text(_REFUSE_THE_KIND, encoding="utf-8")
        self._write_engine_code()
        self.play("")

    def play(self, case: str) -> None:
        """Play ``case``, the text of a script's own part, from the next command on."""
        script = self._root / "case.py"
        write_case(script, case)
        self.play_script(script)

    def play_script(self, script: Path) -> None:
        """Play the case ``script`` starts, from the next command on."""
        self._monkeypatch.setenv(EXEC_ROUTES_SETTING, json.dumps(exec_routes(script)))

    def _write_engine_code(self) -> None:
        """Put the engine's modules on the home, as the kind does before a command that runs the engine's own code."""
        code = self.path / "engine"
        code.mkdir()
        for module in Path(protocol.__file__).parent.glob("*.py"):
            (code / module.name).write_bytes(module.read_bytes())

    def _environment(self, **env: str) -> dict[str, str]:
        return {
            "PATH": os.environ["PATH"],
            "HOME": str(self.path.parent),
            "PYTHONPATH": str(self._site),
            COMPUTE_VARIABLE: str(self._root),
            **env,
        }

    async def spawn(self, command: str, **env: str) -> asyncio.subprocess.Process:
        """Start one command of the engine."""
        process = await asyncio.create_subprocess_exec(
            *resolve_launch([*commands.ENGINE_COMMAND, command]),
            cwd=self.path,
            env=self._environment(**env),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self._processes.append(process)
        return process

    async def run(self, command: str, stdin: bytes = b"") -> tuple[int | None, str]:
        """Run one command to its end: its exit code and its stderr."""
        process = await self.spawn(command)
        async with asyncio.timeout(20):
            _, stderr = await process.communicate(stdin)
        return process.returncode, stderr.decode()

    async def start(self, frame: protocol.StartFrame | None = None) -> tuple[int | None, str]:
        """Run a start to its end."""
        return await self.run("start", start_input(frame))

    async def relay(self, *, output_max_bytes: int = OUTPUT_MAX_BYTES) -> Relay:
        """Start a relay, and send it nothing."""
        process = await self.spawn("attach", TAI_AGENTS_CLAUDE_EXEC_OUTPUT_BYTES=str(output_max_bytes))
        return Relay(process, self.workspace)

    async def relay_exec(self, *, output_max_bytes: int = OUTPUT_MAX_BYTES) -> SandboxExecHandle:
        """Start a relay as the fake sandbox starts the kind's: the handle the kind reads it through."""
        argv = resolve_launch([*commands.ENGINE_COMMAND, commands.Command.ATTACH])
        env = self._environment(TAI_AGENTS_CLAUDE_EXEC_OUTPUT_BYTES=str(output_max_bytes))
        process = await HostProcess.spawn(argv, cwd=str(self.path), env=env, stdin=True)
        handle = HostExecHandle(process, deadline=ExecDeadline.from_now(20))
        self._handles.append(handle)
        return handle

    async def attach(
        self,
        *,
        acknowledged: str | None = None,
        turn: protocol.OpenTurn | None = None,
        asks: list[protocol.RaisedAsk] | None = None,
        output_max_bytes: int = OUTPUT_MAX_BYTES,
    ) -> Relay:
        """Start a relay and read the daemon's ``hello`` on it."""
        relay = await self.relay(output_max_bytes=output_max_bytes)
        await relay.send(protocol.AttachFrame(acknowledged=acknowledged, turn=turn, asks=asks or [], held=[]))
        relay.hello = await relay.read_a(protocol.HelloFrame)
        return relay

    async def started(self, case: str) -> Relay:
        """Play ``case`` in a started engine, and attach to it."""
        self.play(case)
        assert await self.start() == (0, "")
        return await self.attach()

    @property
    def daemons(self) -> list[int]:
        """The process of each daemon the home has had, in the order they came."""
        with contextlib.suppress(FileNotFoundError):
            return [int(line) for line in (self.path / "daemons").read_text().splitlines()]
        return []

    async def wait_until_there(self, name: str) -> None:
        """Return once the home holds the file ``name``."""

        async def there() -> bool:
            return (self.path / name).exists()

        await wait_for_async(there, deadline=20, interval=0.02, message=f"the home never held {name}")

    def open_gate(self) -> None:
        """Let go of the start that reads the home's pipe ``gate``."""
        with (self.path / "gate").open("w"):
            pass

    def is_free(self) -> bool:
        """Whether no daemon lives on the home: its lock can be taken."""
        return not engine_lives(self.path)

    async def wait_until_free(self) -> None:
        """Return once no daemon lives on the home."""
        await wait_for_async(self._is_free, deadline=20, interval=0.02, message="the home's daemon still lives")

    async def _is_free(self) -> bool:
        return self.is_free()

    async def end(self) -> None:
        """End every process the test started, the daemons they left among them."""
        await end_compute_processes(self._root)
        for handle in self._handles:
            await handle.kill()
        for process in self._processes:
            # Reads what is left, so that no pipe outlives the test.
            await process.communicate()
