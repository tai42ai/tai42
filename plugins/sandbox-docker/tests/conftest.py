"""Bind a recording stub app to the ``tai42_app`` handle before the plugin is
imported, and provide the in-memory Docker engine fakes the unit suite drives
and the provider, specs and sessions it builds over them.

The plugin registers its provider through ``tai42_app`` at import time; binding the
stub here (at collection, before any test imports the plugin) captures that
registration so tests can assert on it. No test in this suite needs a live Docker
engine — the spec→payload mapping, the timeout→kill path and the reap/destroy volume
behaviour all run against the fakes below.
"""

from __future__ import annotations

import asyncio
import base64
import importlib
import json
import posixpath
import tarfile
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager
from io import BytesIO
from typing import TYPE_CHECKING, Any, cast

import fakeredis
import pytest
from aiodocker.exceptions import DockerError
from tai42_contract.app import tai42_app
from tai42_contract.sandbox import SandboxError, SandboxSessionSpec, SandboxStreamChunk
from tai42_kit.loop_bound import release_loop_bound_resources
from tai42_kit.sandbox import put_reach_in_force
from tai42_kit.sandbox.conformance_harness import ledger_on, tar_of, with_permissive_policy
from tai42_kit.sandbox.disk_marker import marker_read_command, marker_write_command
from tai42_kit.sandbox.network import ReachPolicy

if TYPE_CHECKING:
    from tai42_sandbox_docker.attach import ExecAttacher, ExecAttachment
    from tai42_sandbox_docker.provider import DockerSandbox
    from tai42_sandbox_docker.sessions import DockerSandboxSession
    from tai42_sandbox_docker.settings import DockerSandboxSettings

# -- The ledger's in-process Redis ---------------------------------------------


@pytest.fixture(autouse=True)
def ledger_redis() -> Iterator[fakeredis.FakeAsyncRedis]:
    """Every sandbox the test builds keeps its ledger on one in-process Redis with Lua, as two workers share one."""
    redis = fakeredis.FakeAsyncRedis(decode_responses=True)
    with ledger_on(redis):
        yield redis


@pytest.fixture(autouse=True)
def open_reach() -> Iterator[None]:
    """A reach in force with no allow-list and no engine host, as a deployment with neither builds it."""
    put_reach_in_force(ReachPolicy(allow_list=(), engine_hosts=(), unread_kinds=()))
    yield
    put_reach_in_force(None)


@pytest.fixture(autouse=True)
async def released_loop() -> AsyncIterator[None]:
    """Every test's loop ends with what the kit keeps for it released, the engine filters' event streams among it."""
    yield
    await release_loop_bound_resources()


# -- The recording stub app ------------------------------------------------------


class StubSandboxes:
    def __init__(self) -> None:
        self.registered_cls: type | None = None

    def register_sandbox(self, cls: type) -> type:
        self.registered_cls = cls
        return cls


class StubApp:
    def __init__(self) -> None:
        self.sandboxes = StubSandboxes()


_stub_app = StubApp()
tai42_app.bind(_stub_app)

# Imported AFTER the bind so the import-time registration lands in the stub.
importlib.import_module("tai42_sandbox_docker")


@pytest.fixture
def stub_app() -> StubApp:
    return _stub_app


# -- In-memory Docker engine fakes ----------------------------------------------


def _not_found(kind: str, ident: str) -> DockerError:
    return DockerError(404, f"no such {kind}: {ident}")


def _container_not_found(container_id: str) -> DockerError:
    """The engine's 404 for a container it does not hold."""
    return DockerError(404, f"No such container: {container_id}")


def _file_not_found(path: str, container_id: str) -> DockerError:
    """The engine's 404 for a container path where nothing is."""
    return DockerError(404, f"Could not find the file {path} in container {container_id}")


# The engine's bound on the components and link targets one evaluation of a path in its scope walks.
_ENGINE_MAX_EVALUATION_STEPS = 255


def is_kill_exec(cmd: list[str]) -> bool:
    """Whether ``cmd`` is the provider's sibling kill exec."""
    from tai42_sandbox_docker.exec_control import KILL_WRAPPER  # imported after the stub app binds

    return cmd[:3] == ["sh", "-c", KILL_WRAPPER]


def wrapped_exec_id(cmd: list[str]) -> str | None:
    """The exec id of a ``cmd`` run under the provider's exec wrapper, else ``None``."""
    from tai42_sandbox_docker.exec_control import EXEC_WRAPPER  # imported after the stub app binds

    return cmd[3] if cmd[:3] == ["sh", "-c", EXEC_WRAPPER] else None


class FakeExec:
    """A fake engine exec whose attach stream replays canned output frames.

    ``block`` makes the stream hang on read so a host-side ``timeout_seconds`` fires,
    exercising the timeout→kill path; closing the stream ends a hanging read.
    """

    def __init__(
        self, *, container: FakeContainer, exec_id: str, cmd: list[str], frames: list[tuple[int, bytes]], exit_code: int
    ):
        self.container = container
        self.id = exec_id
        self.cmd = cmd
        self._frames = frames
        self._exit_code = exit_code
        self.running = True
        self.started = False
        self.inspect_raises = False
        # When set, the engine never answers the exec's inspect.
        self.inspect_hangs = False
        self.inspect_calls = 0
        self.killed = False
        # The stream of an exec the provider attached to.
        self.attachment: FakeAttachment | None = None

    async def inspect(self) -> dict[str, Any]:
        self.inspect_calls += 1
        if self.inspect_hangs:
            await asyncio.Event().wait()
        return self._inspect()

    def _inspect(self) -> dict[str, Any]:
        if self.inspect_raises:
            raise DockerError(500, "exec inspect failed")
        if self.container.inspect_failures and wrapped_exec_id(self.cmd) is not None:
            self.container.inspect_failures -= 1
            raise DockerError(500, "exec inspect failed")
        if self.container.deleted:
            # The engine forgets every exec of a removed container.
            raise _not_found("exec instance", self.cmd[3] if len(self.cmd) > 3 else "")
        # The engine reports an exec it has not started as not running, with no exit code.
        running = self.started and self.running
        ended = self.started and not self.running
        return {"Running": running, "ExitCode": self._exit_code if ended else None}

    def _finish(self) -> None:
        self.running = False


class FakeAttachment:
    """The attached stream of an exec, as :class:`~tai42_sandbox_docker.attach.ExecAttachment` presents it.

    The output replays the exec's frames, then ends as the command exits. The stream ends at
    the engine's end of it (:meth:`engine_ends`, as when the command exited or the connection
    was lost; the output the engine sent before it is still read) or at the provider's
    :meth:`close`; a write after either reports the stream closed. The chunks in
    :attr:`received` are output the attachment already holds: they are read first, and a
    close keeps them, as the attachment's own close keeps whole frames already received.
    """

    def __init__(self, exec_obj: FakeExec) -> None:
        self._exec = exec_obj
        self._frames = list(exec_obj._frames)
        self.written: list[bytes] = []
        self.input_ended = False
        self.ended = False
        # Set by the provider's close of the stream.
        self.closed = asyncio.Event()
        self._ending = asyncio.Event()
        self.received: list[SandboxStreamChunk] = list(exec_obj.container.received)

    async def read(self) -> SandboxStreamChunk | None:
        if self.received:
            return self.received.pop(0)
        if self.closed.is_set():
            return None  # the provider closed the stream: no more output reaches it
        if self._exec.container.block_reads:
            await self._ending.wait()  # hang until the host timeout cancels us or the stream ends
            # Output the engine delivered before its end of the stream is still read.
            return self.received.pop(0) if self.received and not self.closed.is_set() else None
        if self._frames:
            stream_id, data = self._frames.pop(0)
            return SandboxStreamChunk(stream="stderr" if stream_id == 2 else "stdout", data=data)
        self._end()
        if not self._exec.container.attach_drops:
            self._exec._finish()
        # With ``attach_drops`` the attach connection is lost: the stream ends while the command runs on.
        return None

    async def write(self, data: bytes) -> bool:
        if self._exec.container.stdin_ends_stream:
            self.engine_ends()
        if self.ended or self.input_ended:
            return False
        self.written.append(data)
        return True

    def take_received(self) -> list[SandboxStreamChunk]:
        taken, self.received = self.received, []
        return taken

    def end_input(self) -> None:
        if self.ended:
            raise SandboxError("cannot close stdin: the sandbox exec stream is closed")
        self.input_ended = True

    def close(self) -> None:
        self.closed.set()
        self.engine_ends()

    def engine_ends(self) -> None:
        """End the stream from the engine's side: a waiting read ends, and nothing more is written.

        The output the engine sent before its end, the exec's frames, is still read.
        """
        self._end()
        self._ending.set()

    def _end(self) -> None:
        self.ended = True


def attach_fake(exec_obj: FakeExec) -> ExecAttachment:
    """Start ``exec_obj`` attached to a :class:`FakeAttachment`, typed as the attachment it stands in for."""
    exec_obj.started = True
    exec_obj.attachment = FakeAttachment(exec_obj)
    return cast("ExecAttachment", exec_obj.attachment)


class FakeKillAttachment:
    """The attached stream of a sibling kill exec: it replays the kill's output, then the kill exits.

    With the container's ``kill_stream_held`` the engine holds the kill's end once its output is
    read: the stream stays open until the provider closes it, and the kill's exit is never
    recorded. The faults a container models for its commands' streams never reach it.
    """

    def __init__(self, exec_obj: FakeExec) -> None:
        self._exec = exec_obj
        self._frames = list(exec_obj._frames)
        self._closed = asyncio.Event()

    @property
    def closed(self) -> bool:
        return self._closed.is_set()

    async def read(self) -> SandboxStreamChunk | None:
        if self._frames:
            stream_id, data = self._frames.pop(0)
            return SandboxStreamChunk(stream="stderr" if stream_id == 2 else "stdout", data=data)
        if self._exec.container.kill_stream_held:
            await self._closed.wait()
            return None
        self._exec._finish()
        return None

    def close(self) -> None:
        self._closed.set()


# Go's ``io/fs`` ``ModeDir`` and ``ModeSymlink``: the directory and link bits of the mode the engine's path stat
# carries.
GO_MODE_DIR = 1 << 31
_GO_MODE_SYMLINK = 1 << 27


class FakeArchiveResponse:
    """The engine's answer to an archive GET: the path's stat in its header, the tar a body read on demand."""

    # A fake answer rides no engine connection.
    connection = None

    def __init__(self, stat: dict[str, Any], body: bytes) -> None:
        self.status = 200
        self.headers = {"X-Docker-Container-Path-Stat": base64.b64encode(json.dumps(stat).encode()).decode()}
        self._body = body
        self.body_read = False
        self.closed = False

    async def read(self) -> bytes:
        self.body_read = True
        return self._body

    def close(self) -> None:
        self.closed = True

    async def __aenter__(self) -> FakeArchiveResponse:
        return self

    async def __aexit__(self, *_: object) -> None:
        self.closed = True


class FakeEngineQuery:
    """The container's engine, as ``DockerContainer.docker``: the archive GET and PUT its ``_query`` answers."""

    def __init__(self, container: FakeContainer) -> None:
        self._container = container
        self.responses: list[FakeArchiveResponse] = []
        # The path of every archive GET, answered or refused.
        self.requested: list[str] = []

    @asynccontextmanager
    async def _query(
        self,
        path: str,
        method: str = "GET",
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        data: bytes | None = None,
    ) -> AsyncIterator[FakeArchiveResponse]:
        assert path == f"containers/{self._container.id}/archive"
        assert params is not None
        if method == "PUT":
            assert headers == {"Content-Type": "application/x-tar"}
            assert data is not None
            await self._container.extract(params["path"], data, as_own_user=params.get("copyUIDGID") == "true")
            yield FakeArchiveResponse({}, b"")
            return
        assert method == "GET"
        self.requested.append(params["path"])
        response = self._container.archive_response(params["path"])
        self.responses.append(response)
        yield response


class FakeContainer:
    def __init__(self, *, container_id: str, name: str | None, config: dict[str, Any]) -> None:
        self._id = container_id
        self.name = name
        self.config = config
        self.running = False
        # A container the engine stopped: the list reads its state ``exited``.
        self.stopped = False
        # A container another worker is removing: the list reads its state ``removing``, and
        # every delete is the engine's conflict for a removal already in progress.
        self.removing = False
        self.deleted = False
        # The engine's creation instant, epoch seconds, as a listing reports it.
        self.created = time.time()
        self.delete_calls: list[dict[str, bool]] = []
        self.block_reads = False
        # When set, the attach stream of every exec the provider attaches to ends after its
        # frames while the exec runs on, as when the engine connection is lost.
        self.attach_drops = False
        self.execs: list[FakeExec] = []
        # The options of every exec create, beside its command.
        self.exec_options: list[dict[str, Any]] = []
        # The content of the volume mounted at each target: what outlives the container where the volume does.
        self.mounts: dict[str, dict[str, str]] = {}
        self.files: dict[str, bytes | None] = {}
        # The paths of the fifos: entries kept in ``files`` as an empty file, archived back as a fifo.
        self.fifos: set[str] = set()
        # Symbolic links: a link's path to its own target text, relative to the link's directory or absolute.
        self.links: dict[str, str] = {}
        # The user the container names, its create's or else its image's, and the owner of every entry an extract laid.
        self.user = config.get("User", "")
        self.owners: dict[str, tuple[int, int]] = {}
        self.exec_frames: list[tuple[int, bytes]] = [(1, b"")]
        # Output every exec's attachment already holds when it opens.
        self.received: list[SandboxStreamChunk] = []
        self.exec_exit_code = 0
        self.exec_raises = False
        # A custom engine status for an ``exec`` create failure.
        self.exec_error: int | None = None
        self.delete_error: int | None = None
        # When set, ``delete`` raises a connection-level ``OSError`` instead of an
        # engine ``DockerError`` — the daemon-went-away signal a teardown can observe.
        self.delete_conn_error = False
        # When set, every sibling kill exec writes this line on its stderr and exits 1 — a kill
        # that failed inside the container — instead of signalling its target.
        self.kill_failure: bytes | None = None
        # When set, every sibling kill exec writes these output frames and exits 0, in place of
        # the kill's own report.
        self.kill_output: list[tuple[int, bytes]] | None = None
        # When set, the engine holds the end of every sibling kill's stream and its exit code, as
        # while another reader of the container's output has paused with the engine's buffer full.
        self.kill_stream_held = False
        # When set, every sibling kill finds no pidfile or no group though the engine shows its
        # target running, as when the command has just exited or removed its own pidfile.
        self.kill_finds_nothing = False
        # When set, a process the command started still holds the exec's output once a sibling
        # kill is done: the kill reports it, and the stream of an exec it signalled stays open.
        self.kill_leaves_output_held = False
        # When set, the command exits by itself just as its kill signals the process group its
        # unreaped leader still holds: the kill reports it signalled, and the exec keeps its own
        # exit code.
        self.kill_races_exit = False
        # Output still on its way from an exec when a sibling kill signals it: it reaches the
        # exec's attachment before the engine ends the stream.
        self.output_at_kill: list[SandboxStreamChunk] = []
        # When set, the engine never records the exit code of an exec a kill signalled, as while
        # it holds the exec's end behind another reader of the container's output.
        self.killed_exit_unrecorded = False
        # When set, the stream of an exec a kill signalled stays open though the kill found
        # nothing holding its output, as when the engine is slow to end it.
        self.killed_stream_stays_open = False
        # When set, a sibling kill takes this many seconds to reach the engine before it acts, as
        # a real engine round trip does, so a cancellation can land inside it; the event is set
        # once a kill is on its way.
        self.kill_round_trip = 0.0
        self.kill_requested = asyncio.Event()
        self.get_archive_error: int | None = None
        self.docker = FakeEngineQuery(self)
        # How many inspects of a wrapped exec fail with an engine error before they answer again.
        self.inspect_failures = 0
        # When set, the provider's attach to an exec raises this engine error.
        self.attach_error: DockerError | None = None
        # When set, the provider's attach runs this on the started exec's stream before it
        # returns: to hang there, fail there, or have the engine end the stream there.
        self.attach_hook: Callable[[FakeAttachment], Awaitable[None]] | None = None
        # When set, the engine ends every attached stream as a stdin write reaches it, as when
        # the command exits, or the connection is lost, while stdin is still buffered.
        self.stdin_ends_stream = False

    @property
    def id(self) -> str:
        return self._id

    def __contains__(self, key: str) -> bool:
        return key in ("Labels", "Names", "Created")

    def __getitem__(self, key: str) -> Any:
        if key == "Labels":
            return self.config.get("Labels", {})
        if key == "Config":
            return {"Labels": self.config.get("Labels", {})}
        if key == "Created":
            return int(self.created)
        if key == "Names":
            return [f"/{self.name}"] if self.name else []
        if key == "State":
            if self.removing:
                return "removing"
            return "exited" if self.stopped else "running" if self.running else "created"
        raise KeyError(key)

    async def show(self) -> dict[str, Any]:
        return {
            "State": {"Running": self.running},
            "Config": {"Labels": self.config.get("Labels", {})},
            "HostConfig": self.config.get("HostConfig", {}),
            "Name": f"/{self.name}" if self.name else "",
        }

    async def start(self) -> None:
        self.running = True

    async def delete(self, *, force: bool = False, v: bool = False) -> None:
        if self.delete_conn_error:
            raise OSError("connection reset by the engine")
        if self.delete_error is not None:
            raise DockerError(self.delete_error, f"delete {self._id}: engine error")
        if self.removing:
            raise DockerError(409, f"removal of container {self._id} is already in progress")
        self.delete_calls.append({"force": force, "v": v})
        self.deleted = True

    async def exec(self, *, cmd: Any = None, **options: Any) -> FakeExec:
        self.exec_options.append(options)
        if self.deleted:
            raise _container_not_found(self._id)
        if self.exec_error is not None:
            raise DockerError(self.exec_error, f"exec {self._id}: engine error")
        if self.exec_raises:
            raise DockerError(500, "exec create failed")
        cmd_list = list(cmd)
        if is_kill_exec(cmd_list):
            self.kill_requested.set()
            if self.kill_round_trip:
                await asyncio.sleep(self.kill_round_trip)
            # The kill acts once its attach starts it.
            frames, exit_code = [], 0
        elif (marked := self._run_marker_command(cmd_list[4:])) is not None:
            frames, exit_code = marked
        elif cmd_list[4:5] == ["readlink"]:
            frames, exit_code = self._readlink(cmd_list[5:])
        else:
            frames, exit_code = list(self.exec_frames), self.exec_exit_code
        exec_obj = FakeExec(
            container=self,
            exec_id=f"{self._id}-exec-{len(self.execs) + 1}",
            cmd=cmd_list,
            frames=list(frames),
            exit_code=exit_code,
        )
        self.execs.append(exec_obj)
        return exec_obj

    async def attach_exec(self, exec_id: str) -> ExecAttachment:
        """The provider's exec attach: the engine starts exec ``exec_id`` as the attach reaches it."""
        exec_obj = next(e for e in self.execs if e.id == exec_id)
        if is_kill_exec(exec_obj.cmd):
            # The engine starts the sibling kill as its attach reaches it: the kill acts now.
            exec_obj._frames, exec_obj._exit_code = self._kill(exec_obj.cmd[3])
            exec_obj.started = True
            return cast("ExecAttachment", FakeKillAttachment(exec_obj))
        if self.attach_error is not None:
            raise self.attach_error
        attachment = attach_fake(exec_obj)
        if self.attach_hook is not None:
            try:
                await self.attach_hook(cast(FakeAttachment, attachment))
            except BaseException:
                attachment.close()  # an attach that fails or is cancelled closes its stream
                raise
        return attachment

    def _kill(self, exec_id: str) -> tuple[list[tuple[int, bytes]], int]:
        """Model the kill wrapper: its report on its stdout and exit 0, or its failure on its stderr and exit 1.

        A kill that signalled the group reports the status the command ended with as a line of
        its own before its finding, each its own frame.
        """
        if self.kill_failure is not None:
            return [(2, self.kill_failure)], 1
        if self.kill_output is not None:
            return list(self.kill_output), 0
        finding, status = self._kill_finding(exec_id)
        status_line = [] if status is None else [(1, f"{status}\n".encode())]
        return [*status_line, (1, finding.encode() + b"\n")], 0

    def _kill_finding(self, exec_id: str) -> tuple[str, int | None]:
        """Signal the running exec ``exec_id``, or find nothing to kill: the kill's finding, and its status line."""
        from tai42_kit.sandbox.exec_group_scripts import (
            KILL_NOTHING_RUNNING,
            KILL_NOTHING_RUNNING_OUTPUT_HELD,
            KILL_SIGNALLED,
            KILL_SIGNALLED_OUTPUT_HELD,
            KILLED_EXIT_CODE,
        )

        held = self.kill_leaves_output_held
        nothing_running = KILL_NOTHING_RUNNING_OUTPUT_HELD if held else KILL_NOTHING_RUNNING
        if self.kill_finds_nothing:
            return nothing_running, None
        for target in self.execs:
            if wrapped_exec_id(target.cmd) == exec_id and target.started and target.running:
                # The wrapper reaps the signalled command and records its status, which the kill
                # reports: the killed status, or the command's own when it exited by itself first.
                # The engine records the exec's end only once nothing holds its output.
                target.running = self.killed_exit_unrecorded or held
                target.killed = True
                if not self.kill_races_exit:
                    target._exit_code = KILLED_EXIT_CODE
                if target.attachment is not None:
                    target.attachment.received.extend(self.output_at_kill)
                if target.attachment is not None and not (held or self.killed_stream_stays_open):
                    # The signalled wrapper exits, and the engine ends its stream.
                    target.attachment.engine_ends()
                return (KILL_SIGNALLED_OUTPUT_HELD if held else KILL_SIGNALLED), target._exit_code
        return nothing_running, None

    def _run_marker_command(self, argv: list[str]) -> tuple[list[tuple[int, bytes]], int] | None:
        """The kit's disk marker write or read over the mounted volumes; ``None`` for any other command."""
        if len(argv) > 5 and argv == marker_write_command(argv[4], argv[5:]):
            for path in argv[5:]:
                target, name = posixpath.split(path)
                self.mounts[target][name] = argv[4]
            return [], 0
        if len(argv) > 4 and argv == marker_read_command(argv[4:]):
            lines = [self.mounts[posixpath.dirname(path)].get(posixpath.basename(path), "") for path in argv[4:]]
            return [(1, "".join(f"{line}\n" for line in lines).encode())], 0
        return None

    def _readlink(self, operands: list[str]) -> tuple[list[tuple[int, bytes]], int]:
        """``readlink`` of one path: the link's own target on stdout, or exit 1 where the path is no link."""
        (path,) = operands
        at = self._kernel_path(path)
        if self._under_a_file(at) or at not in self.links:
            return [], 1
        return [(1, f"{self.links[at]}\n".encode("utf-8", "surrogateescape"))], 0

    def _kernel_path(self, path: str) -> str:
        """``path`` as the kernel reaches it: every link on an inner component followed, the last one left as it is."""
        parent, name = posixpath.split(path)
        return posixpath.join(self._evaluate(parent), name)

    def _evaluate(self, path: str) -> str:
        """``path`` with every link on it followed as the engine's scope walk evaluates it in the container's root.

        Each component is read from the path resolved so far, ``..`` against it; a missing component is kept; a
        link's target goes in front of the rest, an absolute one from the root. A component under a regular file
        fails its lstat, and a walk past the engine's bound on its steps fails, each with the engine's text.
        """
        rest = posixpath.normpath(path)
        resolved = ""
        steps = 0
        while rest:
            if steps > _ENGINE_MAX_EVALUATION_STEPS:
                raise DockerError(500, f"evalSymlinksInScope: too many links in {path}")
            steps += 1
            part, _, rest = rest.partition("/")
            if not part:
                continue
            at = posixpath.normpath(f"/{resolved}{part}")
            if at == "/":
                resolved = ""
                continue
            if self._under_a_file(at):
                raise DockerError(500, f"lstat {at}: not a directory")
            if at in self.links:
                target = self.links[at]
                if target.startswith("/"):
                    resolved = ""
                rest = f"{target}/{rest}"
                continue
            resolved = f"{resolved}{part}/"
        return posixpath.normpath(f"/{resolved}")

    def _under_a_file(self, path: str) -> bool:
        """Whether a proper ancestor of ``path`` is a regular file."""
        ancestor = posixpath.dirname(path)
        while ancestor != "/":
            if self.files.get(ancestor) is not None:
                return True
            ancestor = posixpath.dirname(ancestor)
        return False

    async def extract(self, path: str, data: bytes, *, as_own_user: bool) -> None:
        """The engine's extract: at the fully resolved directory ``path``, each entry replacing a link at its path.

        An entry belongs to the container's user with ``as_own_user``, else, or where the container names none, to the
        owner it names.
        """
        base = self._evaluate(path)
        if base != "/workspace" and base not in self.files:
            raise _file_not_found(path, self._id)
        if base != "/workspace" and self.files[base] is not None:
            raise DockerError(400, "extraction point is not a directory")
        with tarfile.open(fileobj=BytesIO(data)) as tar:
            for member in tar.getmembers():
                at = self._kernel_path(posixpath.normpath(f"{base}/{member.name}"))
                uid, _, gid = self.user.partition(":")
                named = as_own_user and self.user
                self.owners[at] = (int(uid), int(gid or 0)) if named else (member.uid, member.gid)
                self.links.pop(at, None)
                self.fifos.discard(at)
                if member.issym():
                    self.files.pop(at, None)
                    self.links[at] = member.linkname
                    continue
                if member.isfifo():
                    self.fifos.add(at)
                extracted = tar.extractfile(member)
                self.files[at] = None if member.isdir() else extracted.read() if extracted is not None else b""

    def archive_response(self, path: str) -> FakeArchiveResponse:
        if self.get_archive_error is not None:
            raise DockerError(self.get_archive_error, f"archive {path}: engine error")
        if self.deleted:
            raise _container_not_found(self._id)
        if path.endswith("/."):
            return self._directory_archive_response(path)
        asked = path
        path = self._kernel_path(path)
        name = path.rsplit("/", 1)[-1]
        if self._under_a_file(path):
            # The engine answers a path under a regular file with its lstat's error text, no structured code.
            raise DockerError(500, f"lstat {path}: not a directory")
        if path in self.links:
            # The engine's stat of a link evaluates it; the link's own entry in the tar keeps its target text.
            return _link_archive_response(name, self.links[path], self._evaluate(path))
        # The workspace is the container's mount: a directory whether or not a file was put in it.
        if path != "/workspace" and path not in self.files:
            raise _file_not_found(asked, self._id)
        data = None if path == "/workspace" else self.files[path]
        archive = tar_of(("dir", name, None) if data is None else ("file", name, data))
        mode = GO_MODE_DIR | 0o755 if data is None else 0o644
        stat = {"name": name, "size": 4096 if data is None else len(data), "mode": mode, "mtime": "", "linkTarget": ""}
        return FakeArchiveResponse(stat, archive)

    def _directory_archive_response(self, path: str) -> FakeArchiveResponse:
        """The engine's archive of a directory's ``.``: the directory as ``.`` and every entry under it as ``./…``."""
        directory = self._evaluate(path)
        if directory != "/workspace" and directory not in self.files:
            raise _file_not_found(path, self._id)
        if directory != "/workspace" and self.files[directory] is not None:
            raise DockerError(500, f"lstat {path}: not a directory")
        entries: list[tuple[str, str, bytes | str | None]] = [("dir", ".", None)]
        for at in sorted({*self.files, *self.links}):
            if not at.startswith(f"{directory}/"):
                continue
            name = f"./{posixpath.relpath(at, directory)}"
            if at in self.links:
                entries.append(("sym", name, self.links[at]))
            elif at in self.fifos:
                entries.append(("fifo", name, None))
            elif self.files[at] is None:
                entries.append(("dir", name, None))
            else:
                entries.append(("file", name, self.files[at]))
        stat = {"name": ".", "size": 4096, "mode": GO_MODE_DIR | 0o755, "mtime": "", "linkTarget": ""}
        return FakeArchiveResponse(stat, tar_of(*entries))


def _link_archive_response(name: str, target: str, evaluated: str) -> FakeArchiveResponse:
    """The engine's archive of a symbolic link: its stat naming the ``evaluated`` target, its entry the ``target``."""
    stat = {"name": name, "size": len(target), "mode": _GO_MODE_SYMLINK | 0o777, "mtime": "", "linkTarget": evaluated}
    return FakeArchiveResponse(stat, tar_of(("sym", name, target)))


def bare_container() -> FakeContainer:
    """A container ``c1`` with no name and an empty config."""
    return FakeContainer(container_id="c1", name=None, config={})


class FakeVolume:
    def __init__(self, name: str, *, labels: dict[str, str] | None = None) -> None:
        self.name = name
        self.labels = labels or {}
        self.files: dict[str, str] = {}
        self.in_use = False
        self.deleted = False
        self.delete_forced: bool | None = None

    async def show(self) -> dict[str, Any]:
        return {"Name": self.name, "Labels": dict(self.labels)}

    async def delete(self, force: bool = False) -> None:
        if self.in_use and not force:
            raise DockerError(409, f"remove {self.name}: volume is in use")
        self.delete_forced = force
        self.deleted = True


# The resolvers a helper container reads from its own resolver file, by default.
HELPER_RESOLV_CONF = "nameserver 10.0.2.3\n"

# The listing a helper reads where every tier's jump stands, one IP version's.
JUMPS_LISTING = (
    "-N DOCKER-USER\n-A DOCKER-USER -i tai-sbx-none0 -j TAI-SBX-NONE\n-A DOCKER-USER -i tai-sbx-int0 -j TAI-SBX-INT\n"
    "-A DOCKER-USER -i tai-sbx-egr0 -j TAI-SBX-EGR\n"
    "-P INPUT ACCEPT\n-A INPUT -i tai-sbx-none0 -j TAI-SBX-NONE-IN\n-A INPUT -i tai-sbx-int0 -j TAI-SBX-INT-IN\n"
    "-A INPUT -i tai-sbx-egr0 -j TAI-SBX-EGR-IN\n"
)

# The bridge family's rules a helper reads where its jump and every tier bridge's drop stand.
BRIDGES_LISTING = (
    "*filter\n:FORWARD ACCEPT\n:TAI-SBX-BRIDGES RETURN\n-A FORWARD -j TAI-SBX-BRIDGES\n"
    "-A TAI-SBX-BRIDGES --logical-in tai-sbx-none0 -j DROP\n-A TAI-SBX-BRIDGES --logical-in tai-sbx-int0 -j DROP\n"
    "-A TAI-SBX-BRIDGES --logical-in tai-sbx-egr0 -j DROP\n"
)

# A helper container's run: its exit code, stdout and stderr.
type HelperAnswer = tuple[int, str, str]


def answer_helper(script: str) -> HelperAnswer:
    """The answer to a helper script of an engine whose filter stands: its resolver file, its rules, or a clean exit."""
    from tai42_sandbox_docker.netfilter import JUMPS_SCRIPT, RESOLVERS_SCRIPT  # imported after the stub app binds

    printed = {
        RESOLVERS_SCRIPT: HELPER_RESOLV_CONF,
        JUMPS_SCRIPT: f"{JUMPS_LISTING}--\n{JUMPS_LISTING}--\n{BRIDGES_LISTING}",
    }
    return (0, printed.get(script, ""), "")


def answer_helper_of_a_restarted_engine() -> Callable[[str], HelperAnswer]:
    """The answers of an engine that restarted: no jump stands until an install's script ran."""
    return answer_helper_until_installed("-N DOCKER-USER\n--\n-N DOCKER-USER\n--\n")


def answer_helper_until_installed(listing: str) -> Callable[[str], HelperAnswer]:
    """The answers of an engine whose filter reads as ``listing`` until an install's script ran, and stands after."""
    from tai42_sandbox_docker.netfilter import JUMPS_SCRIPT, RESOLVERS_SCRIPT  # imported after the stub app binds

    installed = False

    def answer(script: str) -> HelperAnswer:
        nonlocal installed
        if script == JUMPS_SCRIPT and not installed:
            return (0, listing, "")
        installed = installed or script not in (JUMPS_SCRIPT, RESOLVERS_SCRIPT)
        return answer_helper(script)

    return answer


class FakeHelperContainer:
    """A one-shot container on the engine's own network namespace: it runs its script as it starts."""

    def __init__(self, docker: FakeDocker, *, container_id: str, config: dict[str, Any]) -> None:
        self._docker = docker
        self.id = container_id
        self.config = config
        self.deleted = False
        self._answer: HelperAnswer | None = None

    @property
    def script(self) -> str:
        return self.config["Cmd"][0]

    async def start(self) -> None:
        self._answer = self._docker.helper_answer(self.script)

    async def wait(self) -> dict[str, Any]:
        assert self._answer is not None
        return {"StatusCode": self._answer[0]}

    async def log(self, *, stdout: bool = False, stderr: bool = False) -> list[str]:
        assert self._answer is not None
        assert stdout != stderr
        return [self._answer[1] if stdout else self._answer[2]]

    async def delete(self, *, force: bool = False) -> None:
        assert force
        self.deleted = True
        # An engine call goes through the loop: what reached the provider meanwhile, an event stream's end among it, is
        # read before the call returns.
        await asyncio.sleep(0)


class FakeEventContent:
    """The body of the engine's event stream: it holds no event, and ends when the engine does."""

    def __init__(self) -> None:
        self.ended = asyncio.Event()

    async def iter_any(self) -> AsyncIterator[bytes]:
        await self.ended.wait()
        for event in tuple[bytes]():
            yield event


class FakeEventResponse:
    # A fake answer rides no engine connection.
    connection = None

    def __init__(self) -> None:
        self.content = FakeEventContent()
        self.released = False

    async def __aenter__(self) -> FakeEventResponse:
        return self

    async def __aexit__(self, *_: object) -> None:
        self.released = True


class _Containers:
    def __init__(self, docker: FakeDocker) -> None:
        self._docker = docker

    async def create(self, config: dict[str, Any], *, name: str | None = None) -> FakeContainer | FakeHelperContainer:
        if config.get("HostConfig", {}).get("NetworkMode") == "host":
            helper = FakeHelperContainer(self._docker, container_id=self._docker.next_id(), config=config)
            self._docker.helpers.append(helper)
            return helper
        if self._docker.create_conn_error:
            raise OSError("connection reset by the engine")
        if self._docker.create_error is not None:
            raise DockerError(self._docker.create_error, "container create failed")
        if name is not None and (standing := self._named(name)) is not None:
            raise DockerError(
                409, f'Conflict. The container name "/{name}" is already in use by container "{standing.id}"'
            )
        container = FakeContainer(container_id=self._docker.next_id(), name=name, config=config)
        image = self._docker.images.held(config["Image"])
        if not container.user and image is not None:
            container.user = image.user or ""
        # A newly-created container inherits the engine's configured exec behaviour.
        container.block_reads = self._docker.default_block_reads
        container.delete_error = self._docker.default_delete_error
        for mount in config["HostConfig"].get("Mounts", []) if "HostConfig" in config else []:
            container.mounts[mount["Target"]] = self._docker.mounted_volume(mount["Source"]).files
        self._docker.store_containers.append(container)
        return container

    # Called with what the engine client's own ``list`` takes: ``all`` and ``filters``.
    async def list(self, **asked: Any) -> list[FakeContainer]:
        filters = asked.get("filters")
        wanted = json.loads(filters)["label"] if filters else []

        def carries(container: FakeContainer) -> bool:
            labels = container.config.get("Labels", {})
            for label in wanted:
                key, sep, value = label.partition("=")
                if key not in labels or (sep and labels[key] != value):
                    return False
            return True

        return [c for c in self._docker.store_containers if not c.deleted and carries(c)]

    async def get(self, name: str) -> FakeContainer:
        standing = self._named(name)
        if standing is None:
            raise _container_not_found(name)
        return standing

    def _named(self, name: str) -> FakeContainer | None:
        return next((c for c in self._docker.store_containers if c.name == name and not c.deleted), None)

    def container(self, container_id: str) -> FakeContainer | _GoneContainer:
        for container in self._docker.store_containers:
            if container.id == container_id and not container.deleted:
                return container
        return _GoneContainer(container_id)


class _GoneContainer:
    """A handle on a container id the engine no longer holds: its delete is the engine's 404."""

    def __init__(self, container_id: str) -> None:
        self.id = container_id

    async def delete(self, *, force: bool = False, v: bool = False) -> None:
        raise _container_not_found(self.id)

    async def show(self) -> dict[str, Any]:
        raise _container_not_found(self.id)

    async def exec(self, **_: Any) -> FakeExec:
        raise _container_not_found(self.id)


class _Volumes:
    def __init__(self, docker: FakeDocker) -> None:
        self._docker = docker

    async def get(self, name: str) -> FakeVolume:
        volume = self._docker.store_volumes.get(name)
        if volume is None or volume.deleted:
            raise _not_found("volume", name)
        return volume

    async def create(self, config: dict[str, Any]) -> FakeVolume:
        """The engine's create: a name that stands gives back that volume as it stands."""
        if config["Name"] in self._docker.volume_create_failures:
            raise DockerError(500, "volume driver unavailable")
        stands = self._docker.store_volumes.get(config["Name"])
        if stands is not None and not stands.deleted:
            return stands
        volume = FakeVolume(config["Name"], labels=config["Labels"])
        self._docker.store_volumes[config["Name"]] = volume
        return volume

    async def list(self, *, filters: Any = None) -> dict[str, Any]:
        return {"Volumes": [{"Name": name} for name in self._docker.store_volumes]}


class _Images:
    def __init__(self, docker: FakeDocker) -> None:
        self._docker = docker

    def held(self, name: str) -> FakeImage | None:
        """The image ``name`` names, by one of its tags or by its id."""
        images = self._docker.store_images
        return images.get(name) or next((image for image in images.values() if image.id == name), None)

    async def inspect(self, name: str) -> dict[str, Any]:
        image = self.held(name)
        if image is None:
            raise _not_found("image", name)
        user = {} if image.user is None else {"User": image.user}
        return {"Id": image.id, "RepoTags": [name], "Config": {**user, "Labels": image.labels}}

    async def pull(self, *, from_image: str, **_: Any) -> list[dict[str, Any]]:
        self._docker.pulled.append(from_image)
        self._docker.seed_image(from_image)
        return []

    async def list(self, *, filters: dict[str, list[str]]) -> list[dict[str, Any]]:
        def selected(name: str, image: FakeImage) -> bool:
            return all(name.partition(":")[0] == wanted for wanted in filters.get("reference", [])) and all(
                label in image.labels for label in filters.get("label", [])
            )

        return [
            {"Id": image.id, "RepoTags": [name], "Labels": image.labels}
            for name, image in self._docker.store_images.items()
            if selected(name, image)
        ]

    async def delete(self, name: str, *, force: bool = False) -> list[dict[str, Any]]:
        assert not force
        if self._docker.store_images.pop(name, None) is None:
            raise _not_found("image", name)
        self._docker.deleted_images.append(name)
        return [{"Untagged": name}]


class _Networks:
    def __init__(self, docker: FakeDocker) -> None:
        self._docker = docker

    async def list(self, *, filters: dict[str, str]) -> list[dict[str, Any]]:
        # The engine's name filter matches a part of the name.
        return [network for name, network in self._docker.store_networks.items() if filters["name"] in name]

    async def create(self, config: dict[str, Any]) -> Any:
        if config["Name"] in self._docker.store_networks:
            raise DockerError(409, f"network with name {config['Name']} already exists")
        self._docker.store_networks[config["Name"]] = {"Name": config["Name"], "Options": config.get("Options", {})}
        self._docker.network_configs.append(config)
        return object()


class FakeImage:
    """An image the engine holds under one name: its id, its user and its labels.

    An image that names no user has the user ``""`` on an engine that reports the field empty, ``None`` on one
    that leaves it out.
    """

    def __init__(self, image_id: str, *, user: str | None = "", labels: dict[str, str] | None = None) -> None:
        self.id = image_id
        self.user = user
        self.labels = labels or {}


def dockerfile_of(context: bytes) -> str:
    """The Dockerfile a build context holds."""
    with tarfile.open(fileobj=BytesIO(context)) as tar:
        member = tar.extractfile("Dockerfile")
        assert member is not None
        return member.read().decode()


def answer_build(dockerfile: str) -> list[dict[str, Any]]:
    """The engine's output of a build that succeeds: a step line per instruction."""
    steps = [line for line in dockerfile.splitlines() if line]
    return [{"stream": f"Step {n}/{len(steps)} : {line}\n"} for n, line in enumerate(steps, start=1)]


class FakeBuild:
    """A build the provider posted: its query, its headers and its Dockerfile, and its output's progress."""

    def __init__(self, params: dict[str, Any], headers: dict[str, str], dockerfile: str) -> None:
        self.params = params
        self.headers = headers
        self.dockerfile = dockerfile
        # Set once the build's output has been read to its end, and once its connection is closed.
        self.read = False
        self.closed = False


class FakeBuildResponse:
    """The build endpoint's answer: its output as lines, held at :attr:`FakeDocker.build_gate` where one is set."""

    # A fake answer rides no engine connection.
    connection = None

    def __init__(self, docker: FakeDocker, build: FakeBuild) -> None:
        self._docker = docker
        self._build = build
        self.content = self._lines()

    async def _lines(self) -> AsyncIterator[bytes]:
        if self._docker.build_gate is not None:
            await self._docker.build_gate.wait()
        messages = self._docker.build_answer(self._build.dockerfile)
        for message in messages:
            yield json.dumps(message).encode() + b"\r\n"
        if self._docker.build_tags and not any("error" in message for message in messages):
            user = [line for line in self._build.dockerfile.splitlines() if line.startswith("USER ")][-1]
            self._docker.store_images[self._build.params["t"]] = FakeImage(
                f"sha256:built-{len(self._docker.builds)}",
                user=user.removeprefix("USER "),
                labels=json.loads(self._build.params["labels"]),
            )
        self._build.read = True

    async def __aenter__(self) -> FakeBuildResponse:
        return self

    async def __aexit__(self, *_: object) -> None:
        # A release before the output's end closes the connection.
        if not self._build.read:
            self._build.closed = True


# What an engine's info says of the caps: one that holds them, and a rootless one no systemd runs, which holds none.
HOLDING_ENGINE_INFO: dict[str, Any] = {
    "CgroupDriver": "systemd",
    "CgroupVersion": "2",
    "MemoryLimit": True,
    "CpuCfsQuota": True,
    "CpuCfsPeriod": True,
}
CAPLESS_ENGINE_INFO: dict[str, Any] = {
    "CgroupDriver": "none",
    "CgroupVersion": "2",
    "MemoryLimit": False,
    "CpuCfsQuota": False,
    "CpuCfsPeriod": False,
}


class _System:
    """The engine's ``system`` surface: its account of itself."""

    def __init__(self, docker: FakeDocker) -> None:
        self._docker = docker

    async def info(self) -> dict[str, Any]:
        self._docker.info_reads += 1
        if self._docker.info_error is not None:
            raise DockerError(self._docker.info_error, "engine info failed")
        return self._docker.info_answer


class FakeDocker:
    """An in-memory stand-in for ``aiodocker.Docker`` covering the surface the
    provider drives."""

    def __init__(self) -> None:
        self.containers = _Containers(self)
        self.volumes = _Volumes(self)
        self.images = _Images(self)
        self.networks = _Networks(self)
        self.system = _System(self)
        # What the engine answers of itself, the status it fails the question with when set, and how often it was asked.
        self.info_answer = HOLDING_ENGINE_INFO
        self.info_error: int | None = None
        self.info_reads = 0
        self.store_containers: list[FakeContainer] = []
        self.store_volumes: dict[str, FakeVolume] = {}
        self.store_images: dict[str, FakeImage] = {}
        self.deleted_images: list[str] = []
        # Every build the provider posted, how the engine answers one, and, when set, what its output waits for.
        self.builds: list[FakeBuild] = []
        self.build_answer: Callable[[str], list[dict[str, Any]]] = answer_build
        self.build_gate: asyncio.Event | None = None
        # Whether a build whose output carries no error is tagged; one is not where the engine went away mid-build.
        self.build_tags = True
        # The networks that stand, by name, as the engine lists each.
        self.store_networks: dict[str, dict[str, Any]] = {}
        self.network_configs: list[dict[str, Any]] = []
        self.pulled: list[str] = []
        # The names of the volumes the engine's driver fails to create.
        self.volume_create_failures: set[str] = set()
        self.default_block_reads = False
        # When set, the next ``containers.create`` raises ``DockerError(create_error)``.
        self.create_error: int | None = None
        # When set, the next ``containers.create`` raises a connection-level ``OSError``.
        self.create_conn_error = False
        # Applied as ``delete_error`` to every container this engine creates.
        self.default_delete_error: int | None = None
        # Every helper container the provider ran, and how the engine answers a helper's script.
        self.helpers: list[FakeHelperContainer] = []
        self.helper_answer: Callable[[str], HelperAnswer] = answer_helper
        # Every event stream the provider opened; when set, opening one raises this.
        self.event_streams: list[FakeEventResponse] = []
        self.events_error: BaseException | None = None
        self._id_counter = 0

    @property
    def helper_scripts(self) -> list[str]:
        return [helper.script for helper in self.helpers]

    @asynccontextmanager
    async def _query(
        self,
        path: str,
        method: str = "GET",
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        data: bytes | None = None,
        timeout: Any = None,
    ) -> AsyncIterator[FakeEventResponse | FakeBuildResponse]:
        if (path, method) == ("build", "POST"):
            assert params is not None
            assert headers is not None
            assert data is not None
            build = FakeBuild(params, headers, dockerfile_of(data))
            self.builds.append(build)
            yield FakeBuildResponse(self, build)
            return
        assert (path, method, params) == ("events", "GET", {"filters": json.dumps({"type": ["daemon"]})})
        if self.events_error is not None:
            raise self.events_error
        response = FakeEventResponse()
        self.event_streams.append(response)
        yield response

    def end_event_streams(self) -> None:
        """End every event stream open, as an engine that restarts does."""
        for stream in self.event_streams:
            stream.content.ended.set()

    def next_id(self) -> str:
        self._id_counter += 1
        return f"container-{self._id_counter}"

    async def attach_exec(self, exec_id: str) -> ExecAttachment:
        """The provider's exec attach, to an exec of any container this engine holds."""
        container = next(c for c in self.store_containers if any(e.id == exec_id for e in c.execs))
        return await container.attach_exec(exec_id)

    def mounted_volume(self, source: str) -> FakeVolume:
        """The volume a container's mount binds: the named one, made anew where none stands, or an anonymous one."""
        volume = self.store_volumes.get(source)
        if volume is None or volume.deleted:
            volume = FakeVolume(source)
            if source:
                self.store_volumes[source] = volume
        return volume

    def seed_image(self, image: str, *, user: str | None = "") -> None:
        self.store_images[image] = FakeImage(f"sha256:{image}", user=user)


# The engine's own image, as a deployment pins it, for the one-shot container that programs its filter.
NETFILTER_IMAGE = "docker:28-dind-rootless@sha256:" + "0" * 64


@pytest.fixture
def fake_docker() -> FakeDocker:
    """An engine holding its own image, as a deployment's does."""
    docker = FakeDocker()
    docker.seed_image(NETFILTER_IMAGE)
    return docker


# -- The provider and its sessions over the fakes ----------------------------------


def docker_settings(**fields: Any) -> DockerSandboxSettings:
    """The provider's settings for an engine at ``tcp://engine:2376``, ``fields`` set over them."""
    from tai42_sandbox_docker.settings import DockerSandboxSettings  # imported after the stub app binds

    settings: dict[str, Any] = {"host": "tcp://engine:2376", "netfilter_image": NETFILTER_IMAGE}
    settings.update(fields)
    return DockerSandboxSettings(**settings)


def engine_error(exc: DockerError) -> SandboxError:
    """``exc`` typed as the engine connection of every session types it."""
    from tai42_sandbox_docker.engine_connection import EngineConnection  # imported after the stub app binds

    return EngineConnection(docker_settings).engine_error(exc)


def docker_sandbox(fake_docker: FakeDocker, **settings_fields: Any) -> DockerSandbox:
    """The provider on ``fake_docker`` under :func:`docker_settings` of ``settings_fields``, its permissive policy
    bound."""
    from tai42_sandbox_docker.provider import DockerSandbox  # imported after the stub app binds

    return with_permissive_policy(
        DockerSandbox(docker=fake_docker, attach=fake_docker.attach_exec, settings=docker_settings(**settings_fields))
    )


def session_spec(**fields: Any) -> SandboxSessionSpec:
    """An ephemeral ``egress`` spec on ``img:1`` under the key ``ws1``, ``fields`` set over it."""
    spec: dict[str, Any] = {
        "image": "img:1",
        "workspace_key": "ws1",
        "durability": "ephemeral",
        "network": "egress",
        "home_path": "/home/user",
        "ttl_seconds": 300,
    }
    spec.update(fields)
    return SandboxSessionSpec(**spec)


def container_session(
    container: FakeContainer,
    *,
    attach: ExecAttacher | None = None,
) -> DockerSandboxSession:
    """A session on ``container`` with no engine behind it, its execs attached by ``attach``, the container's own
    where none is given."""
    from tai42_sandbox_docker.provider import DockerSandbox
    from tai42_sandbox_docker.sessions import DockerSandboxSession  # imported after the stub app binds

    sandbox = DockerSandbox(
        docker=object(), attach=container.attach_exec if attach is None else attach, settings=docker_settings()
    )
    return DockerSandboxSession(
        sandbox=sandbox,
        engine=sandbox._engine,
        session_id=container.id,
        container=container,
        home_path="/home/user",
    )
