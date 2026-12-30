"""Doubles of what the platform hands a kind: the session's runtime and its narrowed sandbox handle.

Both record what the kind did and answer as the test set them to. The sandbox runs no process: an exec's
end is ``on_exec``'s, an interactive exec's output is what the test sends on its ``FakeExecHandle``, and
the workspace is the ``files`` the verbs read and write.
"""

from __future__ import annotations

import asyncio
import io
import posixpath
import tarfile
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import SecretStr
from tai42_contract.agent_kinds import (
    Acknowledged,
    AskExpiryAction,
    BridgeCallResult,
    BridgeTool,
    BridgeToolDefinition,
    ConnectionEntry,
    EngineOrigin,
    HoldEnded,
    KindEvent,
    RuntimeRefused,
)
from tai42_contract.connectors.models import ResolvedConnection
from tai42_contract.interactions.models.formats import AnswerFormat
from tai42_contract.sandbox import (
    ExecResult,
    SandboxDirEntry,
    SandboxError,
    SandboxExecHandle,
    SandboxFileNotFoundError,
    SandboxIsADirectoryError,
    SandboxNotADirectoryError,
    SandboxNotATarStreamError,
    SandboxPathOutsideWorkspaceError,
    SandboxPolicy,
    SandboxRefusedError,
    SandboxStreamChunk,
    SandboxStreamExit,
    SessionSandbox,
)
from tai42_contract.sessions import AgentTemplate, SessionRecord

#: The moment every record and file of the doubles carries.
NOW = datetime(2030, 1, 1, tzinfo=UTC)

#: The ``HOME`` every exec of a ``FakeSessionSandbox`` holds unless the test sets another.
SESSION_HOME = "/session/home"
#: The engine's home in ``SESSION_HOME``.
ENGINE_HOME = f"{SESSION_HOME}/.tai42"
#: The exec that reads the session's ``HOME``.
HOME_READ = ["printenv", "HOME"]

_KILLED = -9


@dataclass(frozen=True)
class ExecCall:
    """One exec the kind asked for, its ``env`` unwrapped."""

    argv: list[str]
    cwd: str | None
    env: dict[str, str]
    stdin: bytes | None
    timeout_seconds: float | None


def _exec_call(
    argv: Sequence[str],
    cwd: str | None,
    env: dict[str, SecretStr] | None,
    stdin: bytes | None,
    timeout_seconds: float | None,
) -> ExecCall:
    unwrapped = {name: value.get_secret_value() for name, value in (env or {}).items()}
    return ExecCall(argv=list(argv), cwd=cwd, env=unwrapped, stdin=stdin, timeout_seconds=timeout_seconds)


class FakeExecHandle(SandboxExecHandle):
    """An interactive exec the test plays: it reads ``written`` and sends the output and the end."""

    def __init__(self, call: ExecCall) -> None:
        self.call = call
        self.written: asyncio.Queue[bytes] = asyncio.Queue()
        self.stdin_closed = False
        self.killed = False
        self._exited = False
        self._drained = False
        self._items: asyncio.Queue[SandboxStreamChunk | SandboxStreamExit | SandboxError] = asyncio.Queue()

    def send(self, data: bytes, stream: Literal["stdout", "stderr"] = "stdout") -> None:
        """The exec writes ``data``."""
        self._items.put_nowait(SandboxStreamChunk(stream=stream, data=data))

    def exit(self, exit_code: int, *, output_truncated: bool = False) -> None:
        """The exec ends with ``exit_code``."""
        self._exited = True
        self._items.put_nowait(SandboxStreamExit(exit_code=exit_code, output_truncated=output_truncated))

    def fail(self, error: SandboxError) -> None:
        """The exec ends with the provider's ``error``, its deadline's among them."""
        self._exited = True
        self._items.put_nowait(error)

    async def write_stdin(self, data: bytes) -> None:
        if self._exited or self.stdin_closed:
            raise SandboxError("the exec takes no more input")
        self.written.put_nowait(data)

    async def close_stdin(self) -> None:
        self.stdin_closed = True

    @property
    def output(self) -> AsyncIterator[SandboxStreamChunk | SandboxStreamExit]:
        return self._stream()

    async def _stream(self) -> AsyncIterator[SandboxStreamChunk | SandboxStreamExit]:
        while not self._drained:
            item = await self._items.get()
            self._drained = not isinstance(item, SandboxStreamChunk)
            if isinstance(item, SandboxError):
                raise item
            yield item

    async def kill(self) -> None:
        self.killed = True
        if not self._exited:
            self.exit(_KILLED)


def exited(code: int, stderr: str = "") -> ExecResult:
    return ExecResult(exit_code=code, stdout="", stderr=stderr)


def _exits_zero(call: ExecCall) -> ExecResult:
    return exited(0)


class FakeSessionSandbox(SessionSandbox):
    """A sandbox handle that runs nothing: each exec is kept in ``execs`` and ends as ``on_exec`` says.

    ``on_exec`` raises to fail the exec. Each interactive exec is put on ``started`` for the test to play;
    ``start_error`` set, the next ones fail to start with it.

    Every exec holds ``home`` as its ``HOME``, ``None`` for none: ``printenv HOME``, kept in ``execs`` as any exec,
    prints it as the session's own does, or raises ``home_error`` where that is set.
    """

    root = "/workspace"
    home: str | None = SESSION_HOME

    def __init__(self, *, scrub_transcript: bool = False, files: Mapping[str, bytes] | None = None) -> None:
        self.execs: list[ExecCall] = []
        self.on_exec: Callable[[ExecCall], ExecResult] = _exits_zero
        self.started: asyncio.Queue[FakeExecHandle] = asyncio.Queue()
        self.start_error: SandboxError | None = None
        self.files: dict[str, bytes] = dict(files or {})
        self.home_error: SandboxError | None = None
        self._policy = SandboxPolicy(egress="egress", isolation="none", scrub_transcript=scrub_transcript, durable=True)

    @property
    def policy(self) -> SandboxPolicy:
        return self._policy

    @property
    def home_reads(self) -> int:
        """How many of ``execs`` read the ``HOME``."""
        return sum(call.argv == HOME_READ for call in self.execs)

    @property
    def workspace_path(self) -> str:
        return self.root

    async def exec(
        self,
        argv: Sequence[str],
        *,
        cwd: str | None = None,
        env: dict[str, SecretStr] | None = None,
        stdin: bytes | None = None,
        timeout_seconds: float,
    ) -> ExecResult:
        call = _exec_call(argv, cwd, env, stdin, timeout_seconds)
        self.execs.append(call)
        if call.argv == HOME_READ:
            if self.home_error is not None:
                raise self.home_error
            return exited(1) if self.home is None else ExecResult(exit_code=0, stdout=f"{self.home}\n", stderr="")
        return self.on_exec(call)

    async def exec_start(
        self,
        argv: Sequence[str],
        *,
        cwd: str | None = None,
        env: dict[str, SecretStr] | None = None,
        timeout_seconds: float | None,
    ) -> FakeExecHandle:
        if self.start_error is not None:
            raise self.start_error
        handle = FakeExecHandle(_exec_call(argv, cwd, env, None, timeout_seconds))
        self.started.put_nowait(handle)
        return handle

    def _resolved(self, path: str) -> str:
        resolved = posixpath.normpath(path)
        if resolved.startswith("/") or resolved.split("/")[0] == "..":
            raise SandboxPathOutsideWorkspaceError(path, self.workspace_path)
        return "" if resolved == "." else resolved

    def _under(self, directory: str) -> dict[str, bytes]:
        prefix = f"{directory}/" if directory else ""
        return {path.removeprefix(prefix): data for path, data in self.files.items() if path.startswith(prefix)}

    def _is_directory(self, path: str) -> bool:
        return not path or bool(self._under(path))

    def _directory(self, path: str) -> dict[str, bytes]:
        resolved = self._resolved(path)
        if resolved in self.files:
            raise SandboxNotADirectoryError(path)
        if not self._is_directory(resolved):
            raise SandboxFileNotFoundError(path)
        return self._under(resolved)

    def _put(self, path: str, data: bytes) -> None:
        resolved = self._resolved(path)
        if self._is_directory(resolved):
            raise SandboxIsADirectoryError(path)
        parent = posixpath.dirname(resolved)
        while parent:
            if parent in self.files:
                raise SandboxRefusedError(f"path {path!r} is under the file {parent!r}")
            parent = posixpath.dirname(parent)
        self.files[resolved] = data

    async def put_file(self, path: str, data: bytes, *, directory: bool = False) -> None:
        if not directory:
            self._put(path, data)
            return
        try:
            with tarfile.open(fileobj=io.BytesIO(data)) as tar:
                unpacked = {member.name: tar.extractfile(member) for member in tar if member.isfile()}
                contents = {name: stream.read() for name, stream in unpacked.items() if stream is not None}
        except tarfile.TarError as exc:
            raise SandboxNotATarStreamError(str(exc)) from exc
        for name, content in contents.items():
            self._put(posixpath.join(path, name), content)

    async def get_file(self, path: str, *, directory: bool = False) -> bytes:
        if directory:
            return tar_of(self._directory(path))
        resolved = self._resolved(path)
        if self._is_directory(resolved):
            raise SandboxIsADirectoryError(path)
        if resolved not in self.files:
            raise SandboxFileNotFoundError(path)
        return self.files[resolved]

    async def list_dir(self, path: str) -> list[SandboxDirEntry]:
        under = self._directory(path)
        return [
            SandboxDirEntry(
                name=name,
                kind="file" if name in under else "dir",
                bytes=len(under.get(name, b"")),
                modified_at=NOW,
            )
            for name in sorted({entry.split("/")[0] for entry in under})
        ]


def tar_of(tree: Mapping[str, bytes]) -> bytes:
    """``tree`` as a tar stream."""
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as tar:
        for path, data in tree.items():
            member = tarfile.TarInfo(path)
            member.size = len(data)
            tar.addfile(member, io.BytesIO(data))
    return stream.getvalue()


@dataclass(frozen=True)
class RaisedAsk:
    """One ask a runtime raised, by the id it returned."""

    ask_id: str
    question: str
    answer_format: AnswerFormat
    options: list[str] | None
    schema: dict[str, Any] | None
    expiry_at: datetime | None
    on_expiry: AskExpiryAction
    frame_id: str


@dataclass(frozen=True)
class BridgeCall:
    """One call made on a bridge."""

    call_id: str
    tool: str
    arguments: dict[str, Any]


def _answers_nothing(call: BridgeCall) -> BridgeCallResult:
    return BridgeCallResult(ok=True)


class FakeToolBridge:
    """The bridge over ``tools``: each call is kept in ``calls`` and ends as ``on_call`` says."""

    def __init__(self, tools: Sequence[BridgeToolDefinition] = ()) -> None:
        self.tools = list(tools)
        self.calls: list[BridgeCall] = []
        self.on_call: Callable[[BridgeCall], BridgeCallResult] = _answers_nothing

    async def call(self, call_id: str, tool: str, arguments: Mapping[str, Any]) -> BridgeCallResult:
        call = BridgeCall(call_id=call_id, tool=tool, arguments=dict(arguments))
        self.calls.append(call)
        return self.on_call(call)

    async def list(self) -> Sequence[BridgeTool]:
        return [BridgeTool(name=tool.name, description=tool.description) for tool in self.tools]

    async def describe(self, name: str) -> BridgeToolDefinition:
        for tool in self.tools:
            if tool.name == name:
                return tool
        raise RuntimeRefused(f"tool {name} is not in the session's reach")

    async def search(self, query: str, max_results: int | None = None) -> Sequence[BridgeTool]:
        found = [tool for tool in await self.list() if query in tool.name or query in tool.description]
        return found[:max_results]


class HeldBridge(FakeToolBridge):
    """A bridge whose calls end once ``release`` is set."""

    def __init__(self) -> None:
        super().__init__()
        self.release = asyncio.Event()

    async def call(self, call_id: str, tool: str, arguments: Mapping[str, Any]) -> BridgeCallResult:
        result = await super().call(call_id, tool, arguments)
        await self.release.wait()
        return result


class _FakeAsker:
    """The asks and the bridge every runtime has."""

    def __init__(self, name: str, bridge: FakeToolBridge) -> None:
        self._name = name
        self._bridge = bridge
        self.asks: list[RaisedAsk] = []

    @property
    def bridge(self) -> FakeToolBridge:
        return self._bridge

    async def ask(
        self,
        question: str,
        answer_format: AnswerFormat,
        *,
        options: list[str] | None = None,
        schema: dict[str, Any] | None = None,
        expiry_at: datetime | None = None,
        on_expiry: AskExpiryAction,
        frame_id: str,
    ) -> str:
        ask_id = f"{self._name}-ask-{len(self.asks) + 1}"
        self.asks.append(RaisedAsk(ask_id, question, answer_format, options, schema, expiry_at, on_expiry, frame_id))
        return ask_id


class FakeWorkRuntime(_FakeAsker):
    """The runtime bound to one open work, its events kept in ``events``."""

    def __init__(self, work_id: str) -> None:
        super().__init__(work_id, FakeToolBridge())
        self.events: list[KindEvent] = []

    async def emit(self, event: KindEvent) -> None:
        self.events.append(event)


class FakeTurnRuntime(_FakeAsker):
    """The runtime bound to a turn the engine opened, its events kept in ``events``.

    ``ended`` is the origin kind its ``end`` was given, in a list: empty until it ended. An ``end`` that names an
    origin kind raises ``end_refusal`` where that is set, and ends nothing.
    """

    def __init__(self, turn: int, origin: EngineOrigin, frame_id: str) -> None:
        super().__init__(f"turn-{turn}", FakeToolBridge())
        self._turn = turn
        self.origin = origin
        self.frame_id = frame_id
        self.events: list[KindEvent] = []
        self.ended: list[str | None] = []
        self.end_refusal: RuntimeRefused | None = None

    @property
    def turn(self) -> int:
        return self._turn

    async def emit(self, event: KindEvent) -> None:
        self.events.append(event)

    async def end(self, origin_kind: str | None = None) -> None:
        if origin_kind is not None and self.end_refusal is not None:
            raise self.end_refusal
        self.ended.append(origin_kind)


class FakeSessionRuntime(_FakeAsker):
    """The unbound runtime of one session.

    ``compute`` is the sandbox handle, ``None`` once the hold dropped it: ``sandbox`` then raises, as the
    platform's does. ``works`` holds the runtime of each open work. ``open_turn`` numbers each turn it opens
    from ``next_turn`` and keeps its runtime in ``turns``, or raises ``open_turn_refusal`` where that is set.
    ``failures`` holds the code and the message of every ``fail``, ``gone`` the message of every ``engine_gone``.
    ``connection_entries`` are those handed with ``credentials``. ``logged`` is what the log holds of the engine's
    frames, as ``acknowledged`` reads it. ``end_hold`` ends the hold its acts go through:
    ``fail``, ``engine_gone`` and ``open_turn`` then raise ``HoldEnded``.
    """

    def __init__(
        self,
        compute: FakeSessionSandbox | None = None,
        *,
        session: SessionRecord | None = None,
        template: AgentTemplate | None = None,
        credentials: Mapping[str, SecretStr | ResolvedConnection] | None = None,
        connection_entries: Sequence[ConnectionEntry] = (),
        tools: Sequence[BridgeToolDefinition] = (),
        event_result_max_bytes: int = 65536,
    ) -> None:
        super().__init__("session", FakeToolBridge(tools))
        self.compute: FakeSessionSandbox | None = compute or FakeSessionSandbox()
        self.held_credentials = dict(credentials or {})
        self.held_connection_entries = tuple(connection_entries)
        self.works: dict[str, FakeWorkRuntime] = {}
        self.next_turn = 1
        self.turns: list[FakeTurnRuntime] = []
        self.open_turn_refusal: Exception | None = None
        self.failures: list[tuple[str, str]] = []
        self.gone: list[str] = []
        self.logged = Acknowledged(frame_id=None, turn=None)
        self._hold_end = asyncio.Event()
        self._session = session or session_record()
        self._template = template or agent_template()
        self._event_result_max_bytes = event_result_max_bytes

    @property
    def session(self) -> SessionRecord:
        return self._session

    @property
    def template(self) -> AgentTemplate:
        return self._template

    @property
    def event_result_max_bytes(self) -> int:
        return self._event_result_max_bytes

    @property
    def sandbox(self) -> FakeSessionSandbox:
        if self.compute is None:
            raise RuntimeRefused(f"session {self._session.id} has no compute up")
        return self.compute

    @property
    def credentials(self) -> Mapping[str, SecretStr | ResolvedConnection]:
        return dict(self.held_credentials)

    @property
    def connection_entries(self) -> Sequence[ConnectionEntry]:
        return self.held_connection_entries

    def work(self, work_id: str) -> FakeWorkRuntime:
        if work_id not in self.works:
            raise RuntimeRefused(f"work {work_id} is not open")
        return self.works[work_id]

    async def open_turn(self, origin: EngineOrigin, frame_id: str) -> FakeTurnRuntime:
        self._through_hold()
        if self.open_turn_refusal is not None:
            raise self.open_turn_refusal
        turn = FakeTurnRuntime(self.next_turn, origin, frame_id)
        self.next_turn += 1
        self.turns.append(turn)
        return turn

    async def acknowledged(self) -> Acknowledged:
        return self.logged

    async def fail(self, code: str, message: str) -> None:
        self._through_hold()
        self.failures.append((code, message))

    async def engine_gone(self, message: str) -> None:
        self._through_hold()
        self.gone.append(message)

    def _through_hold(self) -> None:
        if self.hold_ended:
            raise HoldEnded(f"the hold of session {self._session.id} ended")

    def end_hold(self) -> None:
        self._hold_end.set()

    @property
    def hold_ended(self) -> bool:
        return self._hold_end.is_set()

    async def wait_hold_end(self) -> None:
        await self._hold_end.wait()


def session_record(**changes: Any) -> SessionRecord:
    """An idle session of the ``claude_code`` kind, with ``changes``."""
    fields: dict[str, Any] = {
        "owner": "alice",
        "id": "session-1",
        "key": None,
        "origin": None,
        "forked_from": None,
        "agent": "assistant",
        "agent_version": 1,
        "built_version": 1,
        "started_builds": [],
        "kind": "claude_code",
        "state": "idle",
        "keep_running": False,
        "sandbox_profile": "default",
        "network": "egress",
        "cpu": None,
        "memory_mb": None,
        "disk_class": None,
        "idle_seconds": 300,
        "sandbox_session_id": "sandbox-1",
        "opened_at": NOW,
        "last_turn_at": None,
        "last_work_at": None,
        "last_files_at": None,
        "closed_at": None,
        "expires_at": NOW,
        "expiry_cause": "lifetime",
        "kind_state_until": None,
        "removal_at": None,
        "open_work": {},
        "holder": "worker-1",
        "lease_until": NOW,
    }
    return SessionRecord.model_validate(fields | changes)


def agent_template(**changes: Any) -> AgentTemplate:
    """The first version of a template of the ``claude_code`` kind, with ``changes``."""
    fields: dict[str, Any] = {
        "name": "assistant",
        "version": 1,
        "kind": "claude_code",
        "instructions": "Answer briefly.",
    }
    return AgentTemplate.model_validate(fields | changes)
