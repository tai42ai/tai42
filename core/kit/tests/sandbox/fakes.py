"""An in-memory fake sandbox provider the kit's own tests drive.

It builds on :class:`ManagedSandbox` / :class:`ManagedSandboxSession` exactly as a
real provider does — implementing only the three runtime primitives and a session
subclass — so the ledger, TTL, reap, orphan recovery, policy chokepoint, and the
conformance suite all exercise the SHIPPED base, not a reimplementation. Its
clock is settable so TTL and reap are driven without wall-clock waits, and a few
knobs (``reject_caps``, ``supports_persistent``, ``orphans``) let a test steer the
provider-specific rejection and recovery paths.
"""

from __future__ import annotations

import asyncio
import io
import posixpath
import tarfile
from collections.abc import AsyncIterator, Callable, Sequence
from datetime import UTC, datetime
from typing import Any, ClassVar

from pydantic import SecretStr
from tai42_contract.sandbox import (
    SESSION_MARKER_NAME,
    ExecResult,
    PreparedEnvironment,
    PreparedEnvironmentRef,
    SandboxDirEntry,
    SandboxError,
    SandboxExecHandle,
    SandboxExecTimeoutError,
    SandboxFileNotFoundError,
    SandboxIsADirectoryError,
    SandboxPathOutsideWorkspaceError,
    SandboxPlatformPathError,
    SandboxSession,
    SandboxSessionInfo,
    SandboxSessionSpec,
    SandboxSpecRejectedError,
    SandboxStreamChunk,
    SandboxStreamExit,
)

from tai42_kit.sandbox import (
    LabelledObject,
    ManagedSandbox,
    ManagedSandboxSession,
    SandboxConformanceConfig,
    SandboxDispatchSettings,
    SandboxSettings,
    conformance_bounds,
    conformance_deadline,
    conformance_exec,
    conformance_group_stop,
    conformance_ledger,
    permissive_policy,
    resolve_workspace_path,
)
from tai42_kit.sandbox.exec_kill import OUTPUT_HELD_NOTE
from tai42_kit.sandbox.ledger import SessionRow
from tai42_kit.sandbox.session_marker import (
    check_not_marker_through_link,
    entries_without_marker,
    without_marker,
)

# The cases of the group-stop checks, each with its own exec and markers.
_GROUP_STOP_CASES = ("one-shot", "interactive", "kill")

# What the bound case's command writes before it lingers.
_PAST_BOUND_LEN = len(conformance_bounds._OUTPUT)


def _late_marker(door: str) -> str:
    return conformance_bounds._LATE_MARKERS[door]


def _bounded(result: ExecResult, max_bytes: int) -> ExecResult:
    """A fabricated result held to the exec output bound: the first bytes kept, the rest counted dropped."""
    stdout, stderr = result.stdout.encode(), result.stderr.encode()
    total = len(stdout) + len(stderr)
    if total <= max_bytes:
        return result
    kept_stdout = stdout[:max_bytes]
    kept_stderr = stderr[: max_bytes - len(kept_stdout)]
    return result.model_copy(
        update={
            "stdout": kept_stdout.decode(errors="ignore"),
            "stderr": kept_stderr.decode(errors="ignore"),
            "output_truncated": True,
            "output_bytes_dropped": total - max_bytes,
        }
    )


class FakeExecHandle(SandboxExecHandle):
    """A trivial interactive exec: it echoes whatever stdin it was given as one
    stdout frame, then exits. Enough to exercise the interactive seam's write /
    output / exit / kill / write-after-exit / deadline contract.

    An exec given ``output`` has written it as it starts. A ``sleep N`` exec ends ``N`` seconds
    after it starts; an exec given a ``late`` effect ``(delay, effect)`` runs ``effect``
    ``delay`` seconds after it starts, then ends; any other exec ends when its stdin is closed.
    One still running at its ``timeout_seconds`` is killed then, whether or not its output is
    read, and its output raises
    :class:`SandboxExecTimeoutError`; once :meth:`kill` has returned, the output ends with its
    exit item instead, past the deadline too. An exec given ``held`` is one whose output a
    process it started still holds: it runs on until its deadline, whose timeout notes
    :data:`~tai42_kit.sandbox.exec_kill.OUTPUT_HELD_NOTE`.
    """

    def __init__(
        self,
        argv: Sequence[str],
        *,
        timeout_seconds: float,
        late: tuple[float, Callable[[], None]] | None = None,
        output: bytes = b"",
        held: bool = False,
    ) -> None:
        self._buffer = bytearray(output)
        self._held = held
        self._timeout_seconds = timeout_seconds
        self._ended = asyncio.Event()
        self._timed_out = False
        loop = asyncio.get_running_loop()
        self._timers = [loop.call_later(timeout_seconds, self._on_deadline)]
        if argv[0] == "sleep":
            self._timers.append(loop.call_later(float(argv[1]), self._end))
        if late is not None:
            delay, effect = late
            self._timers.append(loop.call_later(delay, self._run_late, effect))

    def _run_late(self, effect: Callable[[], None]) -> None:
        effect()
        self._end()

    def _end(self) -> None:
        for timer in self._timers:
            timer.cancel()
        self._ended.set()

    def _on_deadline(self) -> None:
        self._timed_out = True
        self._end()

    async def write_stdin(self, data: bytes) -> None:
        if self._ended.is_set():
            raise SandboxError("interactive exec has already exited")
        self._buffer.extend(data)

    async def close_stdin(self) -> None:
        self._end()

    @property
    def output(self) -> AsyncIterator[SandboxStreamChunk | SandboxStreamExit]:
        return self._stream()

    async def _stream(self) -> AsyncIterator[SandboxStreamChunk | SandboxStreamExit]:
        yield SandboxStreamChunk(stream="stdout", data=bytes(self._buffer))
        await self._ended.wait()
        if self._timed_out:
            timeout = SandboxExecTimeoutError(
                timeout_seconds=self._timeout_seconds, stdout_len=len(self._buffer), stderr_len=0
            )
            if self._held:
                timeout.add_note(OUTPUT_HELD_NOTE)
            raise timeout
        yield SandboxStreamExit(exit_code=0)

    async def kill(self) -> None:
        self._timed_out = False
        self._end()


class FakeSandboxSession(ManagedSandboxSession):
    """A session whose workspace is an in-memory file map and whose ``exec``
    interprets the handful of argv the conformance suite drives."""

    # Seam so a non-conformant variant can inject a misbehaving handle without
    # duplicating construction.
    handle_cls: ClassVar[type[FakeExecHandle]] = FakeExecHandle

    def __init__(
        self,
        *,
        sandbox: ManagedSandbox,
        session_id: str,
        workspace_key: str,
        durability: str,
        env: dict[str, str],
        files: dict[str, bytes],
    ) -> None:
        super().__init__(sandbox=sandbox, session_id=session_id)
        self.workspace_key = workspace_key
        self.durability = durability
        self._env = env
        self._files = files
        # The command line of every exec this session was asked to run, as its process list shows it.
        self.command_lines: list[str] = []
        # The symbolic links ``ln -s`` made: a link's path to the path it resolves to.
        self._links: dict[str, str] = {}

    @property
    def workspace_path(self) -> str:
        return f"/ws/{self.workspace_key}"

    def _resolve(self, path: str) -> str:
        return path if path.startswith("/") else f"{self.workspace_path}/{path}"

    def _file_path(self, path: str) -> str:
        """The contained path a file verb of ``path`` reaches, every symbolic link on it followed."""
        named = self._resolve(path)
        pending = [part for part in named.split("/") if part]
        resolved = "/"
        while pending:
            candidate = posixpath.join(resolved, pending.pop(0))
            if candidate in self._links:
                pending[:0] = [part for part in self._links[candidate].split("/") if part]
                resolved = "/"
            else:
                resolved = candidate
        try:
            contained = resolve_workspace_path(resolved, root=self.workspace_path, contain_absolute=True)
        except SandboxPathOutsideWorkspaceError as escape:
            raise SandboxPathOutsideWorkspaceError(path, self.workspace_path) from escape
        check_not_marker_through_link(contained, named=named, root=self.workspace_path, path=path)
        return contained

    async def exec(
        self,
        argv: Sequence[str],
        *,
        cwd: str | None = None,
        env: dict[str, SecretStr] | None = None,
        stdin: bytes | None = None,
        timeout_seconds: float,
        output_max_bytes: int,
    ) -> ExecResult:
        self.command_lines.append(" ".join(argv))
        if list(argv) == conformance_bounds.past_bound_argv("one-shot") and output_max_bytes >= _PAST_BOUND_LEN:
            self._files[self._resolve(_late_marker("one-shot"))] = b""
        return _bounded(
            await self._run(argv, cwd=cwd, env=env, stdin=stdin, timeout_seconds=timeout_seconds), output_max_bytes
        )

    async def _run(
        self,
        argv: Sequence[str],
        *,
        cwd: str | None,
        env: dict[str, SecretStr] | None,
        stdin: bytes | None,
        timeout_seconds: float,
    ) -> ExecResult:
        merged = dict(self._env)
        if env:
            merged.update({key: value.get_secret_value() for key, value in env.items()})
        cmd = list(argv)
        if tuple(cmd) == conformance_exec._PROCESS_LIST_ARGV:
            return ExecResult(exit_code=0, stdout="\n".join(self.command_lines), stderr="")
        for door in ("one-shot", "interactive"):
            if cmd == conformance_bounds.late_marker_probe_argv(door):
                return ExecResult(
                    exit_code=4 if self._resolve(_late_marker(door)) in self._files else 0, stdout="", stderr=""
                )
        if cmd == conformance_bounds.past_bound_argv("one-shot"):
            # Its output passes any bound the suite sets; held to it, the exec is killed before its marker.
            return ExecResult(exit_code=0, stdout="\0" * _PAST_BOUND_LEN, stderr="")
        if cmd[0] == "printenv":
            name = cmd[1]
            if name not in merged:
                return ExecResult(exit_code=1, stdout="", stderr="")
            return ExecResult(exit_code=0, stdout=f"{merged[name]}\n", stderr="")
        if cmd[0] == "pwd":
            resolved = self.workspace_path if cwd is None else self._resolve(cwd)
            return ExecResult(exit_code=0, stdout=f"{resolved}\n", stderr="")
        if cmd[0] == "cat":
            return ExecResult(exit_code=0, stdout=(stdin or b"").decode(), stderr="")
        if cmd[:2] == ["ln", "-s"]:
            link = self._resolve(cmd[3])
            self._links[link] = posixpath.normpath(posixpath.join(posixpath.dirname(link), cmd[2]))
            return ExecResult(exit_code=0, stdout="", stderr="")
        if cmd[:2] == ["head", "-c"]:
            return ExecResult(exit_code=0, stdout=(stdin or b"")[: int(cmd[2])].decode(), stderr="")
        if tuple(cmd) == conformance_deadline._UNREAD_PROBE_ARGV:
            return self._marker_probe(
                conformance_deadline._UNREAD_STARTED_MARKER, conformance_deadline._UNREAD_LATE_MARKER
            )
        for case in _GROUP_STOP_CASES:
            if cmd == conformance_group_stop._left_in_group_probe_argv(case):
                return self._marker_probe(*conformance_group_stop._markers(case))
        if cmd == conformance_group_stop._left_in_group_argv("one-shot"):
            # The one-shot group-stop case's exec: its process left in its group holds its output
            # until the deadline's stop kills it, before its late marker.
            self._files[self._resolve(conformance_group_stop._markers("one-shot")[0])] = b""
            raise SandboxExecTimeoutError(timeout_seconds=timeout_seconds, stdout_len=0, stderr_len=0)
        if tuple(cmd) == conformance_deadline._RECORDED_WRITER_ARGV:
            # The one-shot timeout-count case's writer: two chunks recorded, a third cut by the kill.
            written = 2 * conformance_deadline._WRITTEN_CHUNK_LEN
            self._files[self._resolve(conformance_deadline._WRITTEN_RECORD)] = str(written).encode()
            raise SandboxExecTimeoutError(timeout_seconds=timeout_seconds, stdout_len=written + 100, stderr_len=0)
        if tuple(cmd) == conformance_deadline._HELD_TO_END_ARGV:
            # The read-to-end case's exec: it runs while its writer holds its output.
            await asyncio.sleep(conformance_deadline._HELD_TO_END_SECONDS)
            lines = "".join(f"{i}\n" for i in range(1, conformance_deadline._HELD_TO_END_LINES + 1))
            return ExecResult(exit_code=conformance_deadline._HELD_TO_END_EXIT_CODE, stdout=lines, stderr="")
        if tuple(cmd) == conformance_ledger._IN_FLIGHT_ARGV:
            # The exec in flight across a walk: it writes its start file and ends once its go file is there.
            self._files[self._resolve(conformance_ledger._STARTED_FILE)] = b""
            deadline = asyncio.get_running_loop().time() + timeout_seconds
            while self._resolve(conformance_ledger._GO_FILE) not in self._files:
                if asyncio.get_running_loop().time() > deadline:
                    raise SandboxExecTimeoutError(timeout_seconds=timeout_seconds, stdout_len=0, stderr_len=0)
                await asyncio.sleep(0.01)
            return ExecResult(exit_code=0, stdout="done\n", stderr="")
        if cmd[0] == "sleep":
            if float(cmd[1]) > timeout_seconds:
                raise SandboxExecTimeoutError(timeout_seconds=timeout_seconds, stdout_len=0, stderr_len=0)
            return ExecResult(exit_code=0, stdout="", stderr="")
        return ExecResult(exit_code=0, stdout="", stderr="")

    def _marker_probe(self, started: str, late: str) -> ExecResult:
        """A marker probe's result: exit 3 without the ``started`` marker, 4 with the ``late`` one, else 0."""
        if self._resolve(started) not in self._files:
            return ExecResult(exit_code=3, stdout="", stderr="")
        if self._resolve(late) in self._files:
            return ExecResult(exit_code=4, stdout="", stderr="")
        return ExecResult(exit_code=0, stdout="", stderr="")

    async def exec_start(
        self,
        argv: Sequence[str],
        *,
        cwd: str | None = None,
        env: dict[str, SecretStr] | None = None,
        timeout_seconds: float,
    ) -> SandboxExecHandle:
        self.command_lines.append(" ".join(argv))
        if list(argv) == conformance_bounds.past_bound_argv("interactive"):
            # Its output passes the bound at once; it leaves its late marker unless it is killed first.
            late_marker = self._resolve(_late_marker("interactive"))
            return self.handle_cls(
                argv,
                timeout_seconds=timeout_seconds,
                output=bytes(_PAST_BOUND_LEN),
                late=(conformance_bounds._LINGER_SECONDS, lambda: self._files.__setitem__(late_marker, b"")),
            )
        if tuple(argv) == conformance_deadline._LARGE_OUTPUT_ARGV:
            # The large-output late-read case's exec: its output written, it ends at once.
            output = bytes(conformance_deadline._LARGE_OUTPUT_LEN)
            return self.handle_cls(argv, timeout_seconds=timeout_seconds, late=(0.0, lambda: None), output=output)
        if tuple(argv) == conformance_deadline._LARGE_OUTPUT_THEN_SLEEP_ARGV:
            # The large-output timeout-count case's exec: its output written, it runs on.
            output = bytes(conformance_deadline._LARGE_OUTPUT_LEN)
            return self.handle_cls(argv, timeout_seconds=timeout_seconds, output=output)
        if list(argv) in (conformance_deadline._unread_exec_argv(), conformance_deadline._output_closing_exec_argv()):
            # An unread-exec case's exec: its start marker now, its late marker after its sleep.
            self._files[self._resolve(conformance_deadline._UNREAD_STARTED_MARKER)] = b""
            late_marker = self._resolve(conformance_deadline._UNREAD_LATE_MARKER)
            return self.handle_cls(
                argv,
                timeout_seconds=timeout_seconds,
                late=(
                    conformance_deadline._UNREAD_EXEC_SLEEP_SECONDS,
                    lambda: self._files.__setitem__(late_marker, b""),
                ),
            )
        for case in ("interactive", "kill"):
            if list(argv) == conformance_group_stop._left_in_group_argv(case):
                # An interactive group-stop case's exec: its start marker and line now, its late
                # marker after its left process's sleep, which a stop cuts short.
                started, late = (self._resolve(marker) for marker in conformance_group_stop._markers(case))
                self._files[started] = b""
                return self.handle_cls(
                    argv,
                    timeout_seconds=timeout_seconds,
                    output=conformance_group_stop._LEFT_IN_GROUP_READY,
                    late=(
                        conformance_group_stop._LEFT_IN_GROUP_SLEEP_SECONDS,
                        lambda late=late: self._files.__setitem__(late, b""),
                    ),
                )
        if tuple(argv) in (conformance_exec._BEFORE_KILL_ARGV, conformance_exec._BEFORE_KILL_HELD_ARGV):
            # A kill-keeps-output case's exec: its output written, it runs on until its kill.
            return self.handle_cls(argv, timeout_seconds=timeout_seconds, output=conformance_exec._BEFORE_KILL_OUTPUT)
        if tuple(argv) in (
            conformance_deadline._OUTPUT_HELD_AFTER_EXIT_ARGV,
            conformance_deadline._OUTPUT_HELD_WHILE_RUNNING_ARGV,
        ):
            # An output-holder case's exec: its writer's first bytes written, its output held.
            return self.handle_cls(argv, timeout_seconds=timeout_seconds, output=bytes(4096), held=True)
        return self.handle_cls(argv, timeout_seconds=timeout_seconds)

    async def put_file(self, path: str, data: bytes) -> None:
        self._files[self._file_path(path)] = data

    async def get_file(self, path: str) -> bytes:
        resolved = self._file_path(path)
        if resolved not in self._files:
            if any(name.startswith(f"{resolved.rstrip('/')}/") for name in self._files):
                raise SandboxIsADirectoryError(path)
            raise SandboxFileNotFoundError(path)
        return self._files[resolved]

    async def list_dir(self, path: str) -> list[SandboxDirEntry]:
        resolved = self._file_path(path)
        prefix = resolved.rstrip("/") + "/"
        names = sorted({name[len(prefix) :].split("/")[0] for name in self._files if name.startswith(prefix)})
        stamp = datetime(2020, 1, 1, tzinfo=UTC)
        entries: list[SandboxDirEntry] = []
        for name in names:
            full = prefix + name
            if full in self._files:
                entries.append(SandboxDirEntry(name=name, kind="file", bytes=len(self._files[full]), modified_at=stamp))
            else:
                entries.append(SandboxDirEntry(name=name, kind="directory", bytes=0, modified_at=stamp))
        return entries_without_marker(entries, target=resolved, root=self.workspace_path)

    async def put_directory(self, path: str, tar_stream: bytes) -> None:
        """Each entry lands at its path under ``path``, every link on it followed as the entries before it left
        them, a symbolic-link entry's own name not followed; one landing at the marker, or a hard link to it,
        is refused, and a stream that is no tar fails, before any file is stored."""
        resolved = self._file_path(path)
        marker = posixpath.join(self.workspace_path, SESSION_MARKER_NAME)
        landed: dict[str, bytes] = {}
        try:
            with tarfile.open(fileobj=io.BytesIO(tar_stream)) as archive:
                for member in archive.getmembers():
                    named = posixpath.normpath(posixpath.join(resolved, member.name.lstrip("/")))
                    if member.issym():
                        landing = posixpath.join(self._file_path(posixpath.dirname(named)), posixpath.basename(named))
                    else:
                        landing = self._file_path(named)
                    if landing == marker or (
                        member.islnk() and self._file_path(posixpath.join(resolved, member.linkname)) == marker
                    ):
                        raise SandboxPlatformPathError(member.name)
                    if member.issym():
                        self._links[landing] = posixpath.normpath(
                            posixpath.join(posixpath.dirname(landing), member.linkname)
                        )
                    elif member.isfile():
                        extracted = archive.extractfile(member)
                        assert extracted is not None
                        landed[landing] = extracted.read()
        except tarfile.TarError as exc:
            raise SandboxError(f"put_file(directory=True) failed for {path!r}: {exc}") from exc
        self._files.update(landed)

    async def get_directory(self, path: str) -> bytes:
        resolved = self._file_path(path)
        prefix = resolved.rstrip("/") + "/"
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as archive:
            for name, data in sorted(self._files.items()):
                if name.startswith(prefix):
                    info = tarfile.TarInfo(name[len(prefix) :])
                    info.size = len(data)
                    archive.addfile(info, io.BytesIO(data))
        return without_marker(buffer.getvalue(), target=resolved, root=self.workspace_path)


class FakeSandbox(ManagedSandbox):
    """The in-memory provider. Records the effective spec each create received so a
    test can assert the chokepoint's isolation/label resolution.

    It meets every verb: a session's object is its entry in ``objects``, by descriptor, so a key
    may hold several, and a runtime's destroy ends its own alone; a persistent key's disks are its
    workspace file map and, where the spec names a ``home_path``, its home map, both kept across
    sleep and reap until ``remove_workspace``; an ephemeral session's one disk dies with its object.
    ``orphans`` are objects it lists that no session of its own made. A peer (:meth:`peer`) is a
    second worker over the same hosting layer: it shares the objects, the disks and the prepared
    environments.
    """

    # Seam so a non-conformant variant can inject a misbehaving session.
    session_cls: ClassVar[type[FakeSandboxSession]] = FakeSandboxSession

    def __init__(
        self,
        *,
        reject_caps: bool = True,
        supports_persistent: bool = True,
        ephemeral_persists: bool = False,
        orphans: Sequence[LabelledObject] = (),
        hosting: FakeSandbox | None = None,
        settings: SandboxSettings | None = None,
    ) -> None:
        super().__init__(settings=settings)
        self.reject_caps = reject_caps
        self.supports_persistent = supports_persistent
        self.ephemeral_persists = ephemeral_persists
        self.clock = datetime(2020, 1, 1, tzinfo=UTC)
        self.created_specs: list[SandboxSessionSpec] = []
        self.destroyed: list[tuple[str, bool]] = []
        self.prepare_calls = 0
        self._counter = 0
        if hosting is None:
            self.orphans = list(orphans)
            self.objects: dict[str, LabelledObject] = {}
            self.homes: dict[str, dict[str, bytes]] = {}
            self.prepared: dict[str, str] = {}
            self._persistent: dict[str, dict[str, bytes]] = {}
            self.sessions: dict[str, FakeSandboxSession] = {}
        else:
            self.orphans = hosting.orphans
            self.objects = hosting.objects
            self.homes = hosting.homes
            self.prepared = hosting.prepared
            self._persistent = hosting._persistent
            self.sessions = hosting.sessions

    def peer(self) -> FakeSandbox:
        """A second worker over this fake's hosting layer, built as this one is."""
        return type(self)(
            reject_caps=self.reject_caps,
            supports_persistent=self.supports_persistent,
            ephemeral_persists=self.ephemeral_persists,
            hosting=self,
            settings=self._sandbox_settings_override,
        )

    def objects_of(self, workspace_key: str) -> list[LabelledObject]:
        """The objects the hosting layer holds for ``workspace_key``, in the order they were made."""
        return [obj for obj in self.objects.values() if obj.workspace_key == workspace_key]

    async def describe_session_objects(self, session: SandboxSession) -> str:
        """The hosting layer's account of the objects of ``session``'s key: each listed object and its command lines."""
        key = (await session.info()).workspace_key
        objects = self.objects_of(key)
        if not objects:
            raise AssertionError(f"the fake's hosting layer shows no object for workspace {key}")
        accounts = []
        for obj in objects:
            runtime = self.sessions.get(obj.descriptor)
            execs = "" if runtime is None else "\n".join(runtime.command_lines)
            accounts.append(f"{obj!r}\n{execs}")
        return "\n".join(accounts)

    def _now(self) -> datetime:
        return self.clock

    def dispatch_settings(self) -> SandboxDispatchSettings:
        """The kit-declared dispatch defaults."""
        return SandboxDispatchSettings()

    async def _create_session_resources(self, spec: SandboxSessionSpec) -> ManagedSandboxSession:
        if self.reject_caps and (spec.cpu is not None or spec.memory_mb is not None):
            raise SandboxSpecRejectedError("provider cannot enforce resource caps")
        if not self.supports_persistent and spec.durability == "persistent":
            raise SandboxSpecRejectedError("provider has no durable storage")
        key = str(spec.workspace_key)
        self.created_specs.append(spec)
        session_id = f"sess-{id(self)}-{self._counter}"
        self._counter += 1
        env = {name: value.get_secret_value() for name, value in spec.env.items()}
        # A persistent workspace shares one file map per key (it survives reap); an
        # ephemeral one gets a fresh map that dies with the session. A broken
        # variant may share the map for ephemeral too, so the suite catches it.
        durable_map = spec.durability == "persistent" or self.ephemeral_persists
        files = self._persistent.setdefault(key, {}) if durable_map else {}
        if spec.home_path is not None:
            self.homes.setdefault(key, {})
        self.objects[session_id] = LabelledObject(workspace_key=key, durability=spec.durability, descriptor=session_id)
        session = self.session_cls(
            sandbox=self,
            session_id=session_id,
            workspace_key=key,
            durability=spec.durability,
            env=env,
            files=files,
        )
        self.sessions[session_id] = session
        return session

    async def _destroy_session_resources(self, session: ManagedSandboxSession, *, remove_workspace: bool) -> None:
        assert isinstance(session, FakeSandboxSession)
        self.destroyed.append((session.id, remove_workspace))
        self.objects.pop(session.id, None)
        if remove_workspace and session.durability == "persistent":
            self._persistent.pop(session.workspace_key, None)
            self.homes.pop(session.workspace_key, None)

    async def _list_labelled_objects(self) -> list[LabelledObject]:
        return [*self.objects.values(), *self.orphans]

    async def _destroy_labelled_object(self, obj: LabelledObject) -> None:
        self.destroyed.append((obj.descriptor, False))
        self.objects.pop(obj.descriptor, None)
        if obj in self.orphans:
            self.orphans.remove(obj)

    async def _sleep_session_resources(self, row: SessionRow, runtime: ManagedSandboxSession | None) -> None:
        await self._end_compute(row, runtime, remove_workspace=False)

    async def _remove_workspace_disks(self, workspace_key: str) -> None:
        self._persistent.pop(workspace_key, None)
        self.homes.pop(workspace_key, None)

    async def _prepare_environment(self, environment: PreparedEnvironment) -> PreparedEnvironmentRef:
        self.prepare_calls += 1
        ref = f"fake-env-{len(self.prepared)}"
        self.prepared[environment.cache_key] = ref
        return PreparedEnvironmentRef(cache_key=environment.cache_key, ref=ref)

    async def _remove_prepared_environment(self, ref: PreparedEnvironmentRef) -> None:
        self.prepared.pop(ref.cache_key, None)


class VerbLackingSession(FakeSandboxSession):
    """A session of a provider that lacks the directory verbs and ``list_dir``: the base's refusals stand."""

    put_directory = ManagedSandboxSession.put_directory
    get_directory = ManagedSandboxSession.get_directory
    list_dir = ManagedSandboxSession.list_dir


class VerbLackingSandbox(FakeSandbox):
    """A provider that lacks every refusable verb: sleep, the removal of disks, prepared environments and the
    directory verbs keep the base's refusals."""

    session_cls: ClassVar[type[FakeSandboxSession]] = VerbLackingSession
    _sleep_session_resources = ManagedSandbox._sleep_session_resources
    _remove_workspace_disks = ManagedSandbox._remove_workspace_disks
    _prepare_environment = ManagedSandbox._prepare_environment
    _remove_prepared_environment = ManagedSandbox._remove_prepared_environment


class AlteringFileSession(FakeSandboxSession):
    """A session whose ``get_file`` answers a stored file with a byte appended."""

    async def get_file(self, path: str) -> bytes:
        return await super().get_file(path) + b"~"


class AlteringFileSandbox(FakeSandbox):
    session_cls: ClassVar[type[FakeSandboxSession]] = AlteringFileSession


class ReadFailingSession(FakeSandboxSession):
    """A session whose ``get_file`` fails with a failure other than a missing file."""

    async def get_file(self, path: str) -> bytes:
        raise SandboxError("the read failed")


class ReadFailingSandbox(FakeSandbox):
    session_cls: ClassVar[type[FakeSandboxSession]] = ReadFailingSession


class PhantomFileSession(FakeSandboxSession):
    """A session whose ``get_file`` answers a missing file instead of raising."""

    async def get_file(self, path: str) -> bytes:
        try:
            return await super().get_file(path)
        except SandboxError:
            return b"phantom"


class PhantomFileSandbox(FakeSandbox):
    session_cls: ClassVar[type[FakeSandboxSession]] = PhantomFileSession


class EmptyListingSession(FakeSandboxSession):
    """A session whose ``list_dir`` lists nothing."""

    async def list_dir(self, path: str) -> list[SandboxDirEntry]:
        return []


class EmptyListingSandbox(FakeSandbox):
    session_cls: ClassVar[type[FakeSandboxSession]] = EmptyListingSession


class EmptyDirectorySession(FakeSandboxSession):
    """A session whose directory get answers a tar stream with no member."""

    async def get_directory(self, path: str) -> bytes:
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w"):
            pass
        return buffer.getvalue()


class EmptyDirectorySandbox(FakeSandbox):
    session_cls: ClassVar[type[FakeSandboxSession]] = EmptyDirectorySession


class CommandFailingSession(FakeSandboxSession):
    """A session whose one-shot exec of its provider's ``failing_command`` exits 1."""

    async def _run(
        self,
        argv: Sequence[str],
        *,
        cwd: str | None,
        env: dict[str, SecretStr] | None,
        stdin: bytes | None,
        timeout_seconds: float,
    ) -> ExecResult:
        sandbox = self._sandbox
        assert isinstance(sandbox, CommandFailingSandbox)
        if argv[0] == sandbox.failing_command:
            return ExecResult(exit_code=1, stdout="", stderr=f"{argv[0]}: failed")
        return await super()._run(argv, cwd=cwd, env=env, stdin=stdin, timeout_seconds=timeout_seconds)


class CommandFailingSandbox(FakeSandbox):
    """A provider whose sessions fail every one-shot exec of the command ``failing_command`` names."""

    session_cls: ClassVar[type[FakeSandboxSession]] = CommandFailingSession

    def __init__(self, failing_command: str = "", **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.failing_command = failing_command

    def peer(self) -> FakeSandbox:
        peer = super().peer()
        assert isinstance(peer, CommandFailingSandbox)
        peer.failing_command = self.failing_command
        return peer


class CauseDroppingSandbox(FakeSandbox):
    """A provider whose ``list_sessions`` drops each row's ``state_cause``."""

    async def list_sessions(self) -> list[SandboxSessionInfo]:
        return [info.model_copy(update={"state_cause": None}) for info in await super().list_sessions()]


class ExpiryDroppingSandbox(FakeSandbox):
    """A provider whose session info drops the ``expires_at`` of every session."""

    async def session_info(self, session_id: str, *, runtime: ManagedSandboxSession | None) -> SandboxSessionInfo:
        info = await super().session_info(session_id, runtime=runtime)
        return info.model_copy(update={"expires_at": None})


class NothingReapingSandbox(FakeSandbox):
    """A provider whose reap ends no session, expired or not."""

    async def reap(self) -> list[str]:
        return []


class EveryRowReapingSandbox(FakeSandbox):
    """A provider whose reap ends every session, expired or not."""

    async def reap(self) -> list[str]:
        rows = await self.session_ledger.list_rows()
        for row in rows:
            await self.destroy_session(row.id, remove_workspace=False)
        return [row.id for row in rows]


async def _describe_fake_objects(session: SandboxSession) -> str:
    sandbox = session._sandbox  # type: ignore[attr-defined]  # pyright: ignore[reportAttributeAccessIssue]
    assert isinstance(sandbox, FakeSandbox)
    return await sandbox.describe_session_objects(session)


def fake_config(sandbox: FakeSandbox, **fields: Any) -> SandboxConformanceConfig:
    """The conformance config of ``sandbox``: its peers share its hosting layer, its reader is its own."""
    return SandboxConformanceConfig(
        image="fake:image", make_peer=sandbox.peer, describe_session_objects=sandbox.describe_session_objects, **fields
    )


# The config the kit's tests run a single conformance check under against a fake.
FAKE_CONFORMANCE_CONFIG = SandboxConformanceConfig(
    image="fake:image", make_peer=FakeSandbox, describe_session_objects=_describe_fake_objects
)


def with_permissive_policy(sandbox: FakeSandbox) -> FakeSandbox:
    """``sandbox`` with the permissive policy bound, as a conformance check drives a provider."""
    sandbox.bind_policy(permissive_policy())
    return sandbox


def permissive_sandbox_of(session_cls: type[FakeSandboxSession]) -> FakeSandbox:
    """A fake provider whose sessions are ``session_cls``, its permissive policy bound."""
    sandbox_cls: type[FakeSandbox] = type(
        f"{session_cls.__name__}Sandbox", (FakeSandbox,), {"session_cls": session_cls}
    )
    return with_permissive_policy(sandbox_cls())
