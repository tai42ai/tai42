"""An in-memory fake sandbox provider the kit's own tests drive.

It builds on :class:`ManagedSandbox` / :class:`ManagedSandboxSession` exactly as a real provider
does — the seam's primitives and a session subclass — so the ledger, the verbs, the policy
chokepoint and the conformance suite all exercise the SHIPPED base, not a reimplementation. Its
clock is settable so a TTL is driven without wall-clock waits, its ``acts`` name every primitive and
exec run on it in order, and a few knobs (``reject_caps``, ``supports_persistent``, ``orphans``) let
a test steer the provider's refusals and its listing. :func:`session_spec` is the spec a test
creates a session of.
"""

from __future__ import annotations

import asyncio
import io
import math
import posixpath
import shlex
import tarfile
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, ClassVar

from tai42_contract.sandbox import (
    SANDBOX_DISKS,
    ExecResult,
    PreparedEnvironment,
    PreparedEnvironmentPackages,
    ProviderCapabilities,
    SandboxDirEntry,
    SandboxDisk,
    SandboxEnvironmentCapability,
    SandboxError,
    SandboxExecHandle,
    SandboxExecTimeoutError,
    SandboxFileNotFoundError,
    SandboxIsADirectoryError,
    SandboxIsolation,
    SandboxNetwork,
    SandboxSessionInfo,
    SandboxSessionSpec,
    SandboxSpecRejectedError,
    SandboxStreamChunk,
    SandboxStreamExit,
)

from tai42_kit.sandbox import (
    ClaimRenewal,
    KitSandboxSession,
    ListedCompute,
    ListedEnvironment,
    ManagedSandbox,
    ManagedSandboxSession,
    ProviderObject,
    ProviderRef,
    ReadyEnvironment,
    SandboxConformanceConfig,
    SandboxDiskGoneError,
    SandboxDispatchSettings,
    SandboxSettings,
    conformance_bounds,
    conformance_deadline,
    conformance_env,
    conformance_exec,
    conformance_group_stop,
    conformance_harness,
    conformance_ledger,
    conformance_output_holder,
)
from tai42_kit.sandbox.conformance_harness import EnvironmentTemplate, tar_of, with_permissive_policy
from tai42_kit.sandbox.conformance_key import EMPTY_DIRECTORY_SCRIPT
from tai42_kit.sandbox.disk_marker import disk_marker_paths, marker_read_command, marker_write_command
from tai42_kit.sandbox.environment import path_entries
from tai42_kit.sandbox.exec_channels import ENV_BLOCK_END, base_env_path, base_env_write_command, unwrap_exec
from tai42_kit.sandbox.exec_kill import OUTPUT_HELD_NOTE
from tai42_kit.sandbox.ledger import SessionRow
from tai42_kit.sandbox.network import NetfilterRule, ReachPolicy
from tai42_kit.sandbox.path_walk import walk_workspace_path
from tai42_kit.sandbox.reach_in_force import reach_in_force
from tai42_kit.sandbox.session import PathEntry
from tai42_kit.time_testing import park_until

from .fake_network import INTERNAL_CIDRS, NETWORK_PROBE, FakeSessionNetwork, answer_probe, session_rules

# The cases of the group-stop checks, each with its own exec and markers.
_GROUP_STOP_CASES = ("one-shot", "interactive", "kill")

# What the bound case's command writes before it lingers.
_PAST_BOUND_LEN = len(conformance_bounds._OUTPUT)


def group_stop_case_of(argv: Sequence[str]) -> tuple[str, float] | None:
    """The group-stop case whose exec ``argv`` is, and its left process's sleep; ``None`` for any other exec."""
    for case in _GROUP_STOP_CASES:
        if list(argv[:3]) == ["sh", "-c", conformance_group_stop._left_in_group_script(case)]:
            return case, float(argv[4])
    return None


def _late_marker(door: str) -> str:
    return conformance_bounds._LATE_MARKERS[door]


# What follows a prepared environment's entries on the base-env file's PATH line: the PATH it is sourced under.
_KEPT_PATH = "${PATH:+:$PATH}"


def exported_environment(*exports: bytes) -> dict[str, str]:
    """The environment ``exports``' ``export`` lines leave, a later one over an earlier."""
    words = [word for export in exports for word in shlex.split(export.decode()) if word != "export"]
    env: dict[str, str] = {}
    for word in words:
        name, value = word.split("=", 1)
        if name == "PATH" and value.endswith(_KEPT_PATH):
            value = value.removesuffix(_KEPT_PATH) + (f":{env['PATH']}" if env.get("PATH") else "")
        env[name] = value
    return env


def _printenv(name: str, env: Mapping[str, str]) -> ExecResult:
    """The result of ``printenv name`` run in ``env``."""
    if name not in env:
        return ExecResult(exit_code=1, stdout="", stderr="")
    return ExecResult(exit_code=0, stdout=f"{env[name]}\n", stderr="")


def _cut_block(stdin: bytes, length: int) -> tuple[bytes, bytes]:
    """The environment block of ``length`` bytes at the front of an exec's ``stdin``, and the command's own stdin."""
    if length == 0:
        return b"", stdin
    end = length + len(ENV_BLOCK_END)
    assert stdin[length:end] == ENV_BLOCK_END, "the environment block did not arrive whole"
    return stdin[:length], stdin[end:]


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

    An exec under an environment block (:meth:`await_block`) takes it off its stdin before its command's own.
    One whose command ends by itself with its output (:meth:`end_with`) ends there.
    """

    def __init__(
        self,
        argv: Sequence[str],
        *,
        timeout_seconds: float | None,
        late: tuple[float, Callable[[], None]] | None = None,
        output: bytes = b"",
        held: bool = False,
    ) -> None:
        self.argv = list(argv)
        self._buffer = bytearray(output)
        self._held = held
        self._exit_code = 0
        self._block_length = 0
        self._block: bytes | None = b""
        self._on_block: Callable[[bytes], None] | None = None
        self._timeout_seconds = math.inf if timeout_seconds is None else timeout_seconds
        self._ended = asyncio.Event()
        self._timed_out = False
        loop = asyncio.get_running_loop()
        self._timers: list[asyncio.TimerHandle] = []
        if timeout_seconds is not None:
            self._timers.append(loop.call_later(timeout_seconds, self._on_deadline))
        if argv[0] == "sleep":
            self._timers.append(loop.call_later(float(argv[1]), self._end))
        if late is not None:
            delay, effect = late
            self._timers.append(loop.call_later(delay, self._run_late, effect))

    def await_block(self, length: int, on_block: Callable[[bytes], None]) -> None:
        """Read the first write as the environment block of ``length`` bytes, none where ``length`` is 0.

        ``on_block`` is called with the block once it is read.
        """
        if length:
            self._block_length, self._block, self._on_block = length, None, on_block
        else:
            on_block(b"")

    def end_with(self, output: bytes, *, exit_code: int) -> None:
        """End the exec, its command having written ``output`` and exited with ``exit_code``."""
        self._buffer.extend(output)
        self._exit_code = exit_code
        self._end()

    @property
    def block(self) -> bytes:
        """The environment block this exec read."""
        assert self._block is not None, "no environment block reached the exec"
        return self._block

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
        if self._block is None:
            self._block, data = _cut_block(data, self._block_length)
            assert self._on_block is not None
            self._on_block(self._block)
        self._buffer.extend(data)

    async def close_stdin(self) -> None:
        self._end()

    @property
    def output(self) -> AsyncIterator[SandboxStreamChunk | SandboxStreamExit]:
        return self._stream()

    async def _stream(self) -> AsyncIterator[SandboxStreamChunk | SandboxStreamExit]:
        yield SandboxStreamChunk(stream="stdout", data=bytes(self._buffer))
        await park_until(self._ended)
        if self._timed_out:
            timeout = SandboxExecTimeoutError(
                timeout_seconds=self._timeout_seconds, stdout_len=len(self._buffer), stderr_len=0
            )
            if self._held:
                timeout.add_note(OUTPUT_HELD_NOTE)
            raise timeout
        yield SandboxStreamExit(exit_code=self._exit_code)

    @property
    def running(self) -> bool:
        """Whether the exec has not ended: neither by itself, nor by its deadline, nor by a stop."""
        return not self._ended.is_set()

    def stop(self) -> None:
        """End the exec, its deadline never met."""
        self._timed_out = False
        self._end()

    async def kill(self) -> None:
        self.stop()


class FakeSandboxSession(ManagedSandboxSession):
    """A session whose workspace and home are in-memory file maps and whose ``_exec``
    interprets the handful of argv the kit and the conformance suite drive.

    ``files`` maps the workspace's absolute paths; ``home`` the home's, relative to its mount, so a
    kept home is the same disk at whichever path a later spec mounts it. ``private_files`` holds what a create wrote
    to the compute's private directory."""

    # Seam so a non-conformant variant can inject a misbehaving handle without
    # duplicating construction.
    handle_cls: ClassVar[type[FakeExecHandle]] = FakeExecHandle

    def __init__(
        self,
        *,
        sandbox: FakeSandbox,
        session_id: str,
        workspace_key: str,
        durability: str,
        home_path: str,
        files: dict[str, bytes],
        home: dict[str, bytes],
        network: FakeSessionNetwork,
    ) -> None:
        super().__init__(sandbox=sandbox, session_id=session_id)
        self._fake = sandbox
        self.workspace_key = workspace_key
        self.durability = durability
        self._files = files
        self._home = home
        self._home_path = home_path
        self.network = network
        self._acts = sandbox.acts
        self._ended = False
        self.handles: list[FakeExecHandle] = []
        self.private_files: dict[str, bytes] = {}
        # The command line of every exec this session was asked to run, as its process list shows it.
        self.command_lines: list[str] = []
        # A symbolic link's path, to its own target text.
        self._links: dict[str, str] = {}
        # The directories, fifos and hard links made and the modes given, by path; a hard link's ``linkname``
        # is the path it shares its file with.
        self._members: dict[str, tarfile.TarInfo] = {}

    @property
    def workspace_path(self) -> str:
        return f"/ws/{self.workspace_key}"

    @property
    def home_path(self) -> str:
        return self._home_path

    @property
    def private_dir_path(self) -> str:
        return "/private"

    async def end(self) -> None:
        """End the compute's execs: each interactive one stopped, a one-shot one at its next step."""
        self._ended = True
        for handle in self.handles:
            handle.stop()

    def _run_marker_command(self, cmd: list[str]) -> ExecResult | None:
        """The result of a disk marker command over this session's two disks; ``None`` for any other."""
        paths = disk_marker_paths(workspace_path=self.workspace_path, home_path=self.home_path)
        disks = ((self._files, paths[0]), (self._home, posixpath.relpath(paths[1], self.home_path)))
        if cmd == marker_write_command(self.workspace_key, paths):
            for disk, path in disks:
                disk[path] = f"{self.workspace_key}\n".encode()
            return ExecResult(exit_code=0, stdout="", stderr="")
        if cmd == marker_read_command(paths):
            lines = [disk.get(path, b"").decode().split("\n", 1)[0] for disk, path in disks]
            return ExecResult(exit_code=0, stdout="".join(f"{line}\n" for line in lines), stderr="")
        return None

    def _on_disk(self, path: str) -> tuple[dict[str, bytes], str]:
        """The file map of the disk the absolute ``path`` is on, and its name there."""
        if path.startswith(f"{self.home_path}/"):
            return self._home, posixpath.relpath(path, self.home_path)
        return self._files, path

    def _run_disk_command(self, cmd: list[str], stdin: bytes | None) -> ExecResult | None:
        """The result of a command on a file or a whole disk by its absolute path; ``None`` for any other."""
        done = ExecResult(exit_code=0, stdout="", stderr="")
        if cmd[:3] == ["sh", "-c", EMPTY_DIRECTORY_SCRIPT]:
            (self._home if cmd[4] == self.home_path else self._files).clear()
            return done
        if cmd[0] not in ("cat", "tee", "rm") or not cmd[-1].startswith("/"):
            return None
        disk, name = self._on_disk(cmd[-1])
        if cmd[0] == "tee":
            disk[name] = stdin or b""
        elif cmd[0] == "rm":
            disk.pop(name, None)
        elif name in disk:
            return done.model_copy(update={"stdout": disk[name].decode()})
        else:
            return ExecResult(exit_code=1, stdout="", stderr=f"cat: {cmd[-1]}: No such file or directory")
        return done

    def _run_tree_command(self, cmd: list[str]) -> ExecResult | None:
        """The result of a command that makes, modes or removes an entry of the workspace; ``None`` for any other."""
        match cmd:
            case ["ln", "-s", target, name]:
                self._links[self._resolve(name)] = target
            case ["ln", linked, name]:
                shared, path = self._resolve(linked), self._resolve(name)
                self._files[path] = self._files[shared]
                held = self._members.get(shared, tarfile.TarInfo())
                self._set_member(path, tarfile.LNKTYPE, held.mode).linkname = shared
            case ["mkfifo", "-m", mode, name]:
                self._set_member(self._resolve(name), tarfile.FIFOTYPE, int(mode, 8))
            case ["mkdir", "-m", mode, name]:
                self._set_member(self._resolve(name), tarfile.DIRTYPE, int(mode, 8))
            case ["chmod", "g-s", name]:
                path = self._resolve(name)
                held = self._members.get(path)
                self._set_member(path, tarfile.DIRTYPE, (0o755 if held is None else held.mode) & ~0o2000)
            case ["chmod", mode, name]:
                path = self._resolve(name)
                self._set_member(path, tarfile.REGTYPE if path in self._files else tarfile.DIRTYPE, int(mode, 8))
            case ["rm", "-r", name] | ["rm", name]:
                path = self._resolve(name)
                for under in (path, *self._paths_under(path)):
                    for held_by_path in (self._files, self._links, self._members):
                        held_by_path.pop(under, None)
            case _:
                return None
        return ExecResult(exit_code=0, stdout="", stderr="")

    def _set_member(self, path: str, kind: bytes, mode: int) -> tarfile.TarInfo:
        member = self._members[path] = tarfile.TarInfo()
        member.type, member.mode = kind, mode
        return member

    def _resolve(self, path: str) -> str:
        return path if path.startswith("/") else f"{self.workspace_path}/{path}"

    async def _stat(self, path: str) -> PathEntry | None:
        if path in self._links:
            return PathEntry("symlink", self._links[path])
        if path in self._files:
            return PathEntry("file", None)
        member = self._members.get(path)
        if member is not None:
            return PathEntry("directory" if member.isdir() else "other", None)
        if any(name.startswith(f"{path}/") for name in (*self._files, *self._links, *self._members)):
            return PathEntry("directory", None)
        return None

    async def _exec(
        self,
        argv: Sequence[str],
        *,
        cwd: str,
        stdin: bytes | None = None,
        timeout_seconds: float,
        max_output_bytes: int,
    ) -> ExecResult:
        command, length = self._start_exec(argv)
        marked = self._run_marker_command(command)
        if marked is not None:
            return marked
        env_file = base_env_path(self.private_dir_path)
        if command == base_env_write_command(env_file):
            self.private_files[env_file] = stdin or b""
            return ExecResult(exit_code=0, stdout="", stderr="")
        block, stdin = _cut_block(stdin or b"", length)
        if command == conformance_bounds.past_bound_argv("one-shot") and max_output_bytes >= _PAST_BOUND_LEN:
            self._files[self._resolve(_late_marker("one-shot"))] = b""
        env = self._exec_environment(block, interactive=False)
        result = await self._run(command, cwd=cwd, env=env, stdin=stdin, timeout_seconds=timeout_seconds)
        return _bounded(result, max_output_bytes)

    def _exec_environment(self, block: bytes, *, interactive: bool) -> dict[str, str]:
        """The environment an exec under ``block`` runs in: the base-env file's, the block's over it."""
        return exported_environment(self.private_files.get(base_env_path(self.private_dir_path), b""), block)

    def _start_exec(self, argv: Sequence[str]) -> tuple[list[str], int]:
        """Record the exec of ``argv``; return the command it runs and the length of its environment block."""
        if self._ended:
            raise SandboxError("no compute of this session stands")
        self.command_lines.append(" ".join(argv))
        wrapped = unwrap_exec(argv)
        if wrapped is None:
            command, length = list(argv), 0
        else:
            assert wrapped.env_file in self.private_files, "the compute holds no base environment"
            command, length = wrapped.argv, wrapped.block_length
        self._acts.append(("exec", command))
        return command, length

    async def _run(
        self,
        argv: Sequence[str],
        *,
        cwd: str,
        env: dict[str, str],
        stdin: bytes,
        timeout_seconds: float,
    ) -> ExecResult:
        cmd = list(argv)
        ran = self._run_disk_command(cmd, stdin) or self._run_tree_command(cmd)
        if ran is not None:
            return ran
        probed = await answer_probe(self.network, cmd)
        if probed is not None:
            return probed
        installed = self._fake.package_command(cmd[0], env.get("PATH", ""))
        if installed is not None:
            return installed
        if tuple(cmd) == conformance_env._PROCESS_LIST_ARGV:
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
            return _printenv(cmd[1], env)
        if cmd[0] == "pwd":
            return ExecResult(exit_code=0, stdout=f"{cwd}\n", stderr="")
        if cmd[0] == "cat":
            return ExecResult(exit_code=0, stdout=stdin.decode(), stderr="")
        if cmd[:2] == ["head", "-c"]:
            return ExecResult(exit_code=0, stdout=stdin[: int(cmd[2])].decode(), stderr="")
        if cmd[:3] == ["sh", "-c", conformance_harness._FILE_LOOK_SCRIPT]:
            return ExecResult(exit_code=0 if self._resolve(cmd[4]) in self._files else 1, stdout="", stderr="")
        if cmd[:3] == ["sh", "-c", conformance_harness._FILE_READ_SCRIPT]:
            if self._resolve(cmd[4]) not in self._files:
                return ExecResult(exit_code=3, stdout="", stderr="")
            return ExecResult(exit_code=0, stdout=self._files[self._resolve(cmd[4])].decode(), stderr="")
        if cmd[:2] == ["rm", "-f"]:
            for name in cmd[2:]:
                self._files.pop(self._resolve(name), None)
            return ExecResult(exit_code=0, stdout="", stderr="")
        if tuple(cmd) == conformance_deadline._UNREAD_PROBE_ARGV:
            return self._unread_probe()
        for case in _GROUP_STOP_CASES:
            if cmd == conformance_group_stop._left_in_group_probe_argv(case):
                return self._marker_probe(*conformance_group_stop._markers(case))
        if (group_stop_case := group_stop_case_of(cmd)) is not None and group_stop_case[0] == "one-shot":
            # The one-shot group-stop case's exec: its process left in its group holds its output
            # until the deadline's stop kills it, before its late marker.
            self._files[self._resolve(conformance_group_stop._markers("one-shot")[0])] = b""
            raise SandboxExecTimeoutError(timeout_seconds=timeout_seconds, stdout_len=0, stderr_len=0)
        if tuple(cmd) == conformance_deadline._RECORDED_WRITER_ARGV:
            # The one-shot timeout-count case's writer: two chunks recorded, a third cut by the kill.
            written = 2 * conformance_deadline._WRITTEN_CHUNK_LEN
            self._files[self._resolve(conformance_deadline._WRITTEN_RECORD)] = str(written).encode()
            raise SandboxExecTimeoutError(timeout_seconds=timeout_seconds, stdout_len=written + 100, stderr_len=0)
        if tuple(cmd) == conformance_output_holder._HELD_TO_END_ARGV:
            # The read-to-end case's exec: it runs while its writer holds its output.
            await asyncio.sleep(conformance_output_holder._HELD_TO_END_SECONDS)
            lines = "".join(f"{i}\n" for i in range(1, conformance_output_holder._HELD_TO_END_LINES + 1))
            return ExecResult(exit_code=conformance_output_holder._HELD_TO_END_EXIT_CODE, stdout=lines, stderr="")
        if tuple(cmd) == conformance_ledger._IN_FLIGHT_ARGV:
            # The exec in flight across a recovery: it writes its start file and ends once its go file is there.
            self._files[self._resolve(conformance_ledger._STARTED_FILE)] = b""
            deadline = asyncio.get_running_loop().time() + timeout_seconds
            while self._resolve(conformance_ledger._GO_FILE) not in self._files:
                if self._ended:
                    raise SandboxError("the compute ended while the exec ran")
                if asyncio.get_running_loop().time() > deadline:
                    raise SandboxExecTimeoutError(timeout_seconds=timeout_seconds, stdout_len=0, stderr_len=0)
                await asyncio.sleep(0.01)
            return ExecResult(exit_code=0, stdout="done\n", stderr="")
        if cmd[0] == "sleep":
            if float(cmd[1]) > timeout_seconds:
                raise SandboxExecTimeoutError(timeout_seconds=timeout_seconds, stdout_len=0, stderr_len=0)
            return ExecResult(exit_code=0, stdout="", stderr="")
        return ExecResult(exit_code=0, stdout="", stderr="")

    def _unread_probe(self) -> ExecResult:
        """The unread-exec probe's result: exit 3 without the start marker, 4 while an unread-exec case's exec runs."""
        if self._resolve(conformance_deadline._UNREAD_STARTED_MARKER) not in self._files:
            return ExecResult(exit_code=3, stdout="", stderr="")
        unread = (conformance_deadline._unread_exec_argv(), conformance_deadline._output_closing_exec_argv())
        if any(handle.running and handle.argv in unread for handle in self.handles):
            return ExecResult(exit_code=4, stdout="", stderr="")
        return ExecResult(exit_code=0, stdout="", stderr="")

    def _marker_probe(self, started: str, late: str) -> ExecResult:
        """A marker probe's result: exit 3 without the ``started`` marker, 4 with the ``late`` one, else 0."""
        if self._resolve(started) not in self._files:
            return ExecResult(exit_code=3, stdout="", stderr="")
        if self._resolve(late) in self._files:
            return ExecResult(exit_code=4, stdout="", stderr="")
        return ExecResult(exit_code=0, stdout="", stderr="")

    async def _exec_start(self, argv: Sequence[str], *, cwd: str, timeout_seconds: float | None) -> SandboxExecHandle:
        command, length = self._start_exec(argv)
        handle = self._interactive(command, timeout_seconds=timeout_seconds)
        handle.await_block(length, lambda block: self._run_interactive(handle, command, block))
        self.handles.append(handle)
        return handle

    def _run_interactive(self, handle: FakeExecHandle, argv: Sequence[str], block: bytes) -> None:
        """Run what the interactive exec ``argv`` does once its environment ``block`` is read."""
        if argv[0] == "printenv":
            printed = _printenv(argv[1], self._exec_environment(block, interactive=True))
            handle.end_with(printed.stdout.encode(), exit_code=printed.exit_code)

    def _interactive(self, argv: Sequence[str], *, timeout_seconds: float | None) -> FakeExecHandle:
        if list(argv) == conformance_bounds.past_bound_argv("interactive"):
            # Its output passes the bound at once; it leaves its late marker unless it is killed first.
            late_marker = self._resolve(_late_marker("interactive"))
            return self.handle_cls(
                argv,
                timeout_seconds=timeout_seconds,
                output=bytes(_PAST_BOUND_LEN),
                late=(conformance_bounds._LINGER_SECONDS, lambda: self._files.__setitem__(late_marker, b"")),
            )
        if tuple(argv) in (conformance_deadline._LATE_READ_ARGV, conformance_deadline._COUNTED_ARGV):
            # The late-read and the timeout-count cases' exec: it echoes its input, leaving its given marker.
            self._files[self._resolve(conformance_deadline._GIVEN_MARKER)] = b""
            return self.handle_cls(argv, timeout_seconds=timeout_seconds)
        if tuple(argv) == conformance_deadline._LARGE_OUTPUT_ARGV:
            # The large-output late-read case's exec: its output written and its given marker left, it ends at once.
            self._files[self._resolve(conformance_deadline._GIVEN_MARKER)] = b""
            output = bytes(conformance_deadline._LARGE_OUTPUT_LEN)
            return self.handle_cls(argv, timeout_seconds=timeout_seconds, late=(0.0, lambda: None), output=output)
        if tuple(argv) == conformance_deadline._LARGE_RECORDED_WRITER_ARGV:
            # The large-output timeout-count case's writer: its output written and recorded, it runs on.
            written = conformance_deadline._LARGE_OUTPUT_LEN
            self._files[self._resolve(conformance_deadline._WRITTEN_RECORD)] = str(written).encode()
            return self.handle_cls(argv, timeout_seconds=timeout_seconds, output=bytes(written))
        if list(argv) in (conformance_deadline._unread_exec_argv(), conformance_deadline._output_closing_exec_argv()):
            # An unread-exec case's exec: its start marker now, then it runs on through its sleep.
            self._files[self._resolve(conformance_deadline._UNREAD_STARTED_MARKER)] = b""
            return self.handle_cls(
                argv,
                timeout_seconds=timeout_seconds,
                late=(conformance_deadline._UNREAD_EXEC_SLEEP_SECONDS, lambda: None),
            )
        if (group_stop_case := group_stop_case_of(argv)) is not None:
            # An interactive group-stop case's exec: its start marker and line now, its late
            # marker after its left process's sleep, which a stop cuts short.
            case, sleep_seconds = group_stop_case
            started, late = (self._resolve(marker) for marker in conformance_group_stop._markers(case))
            self._files[started] = b""
            return self.handle_cls(
                argv,
                timeout_seconds=timeout_seconds,
                output=conformance_group_stop._LEFT_IN_GROUP_READY,
                late=(sleep_seconds, lambda: self._files.__setitem__(late, b"")),
            )
        if tuple(argv) in (conformance_exec._BEFORE_KILL_ARGV, conformance_exec._BEFORE_KILL_HELD_ARGV):
            # A kill-keeps-output case's exec: its output written, it runs on until its kill.
            return self.handle_cls(argv, timeout_seconds=timeout_seconds, output=conformance_exec._BEFORE_KILL_OUTPUT)
        if tuple(argv) in (
            conformance_output_holder._OUTPUT_HELD_AFTER_EXIT_ARGV,
            conformance_output_holder._OUTPUT_HELD_WHILE_RUNNING_ARGV,
        ):
            # An output-holder case's exec: its writer's first bytes written, its output held.
            return self.handle_cls(argv, timeout_seconds=timeout_seconds, output=bytes(4096), held=True)
        return self.handle_cls(argv, timeout_seconds=timeout_seconds)

    async def _put_file(self, path: str, data: bytes, *, existing_directory: str) -> None:
        self._files[path] = data

    async def _get_file(self, path: str) -> bytes:
        if path not in self._files:
            if any(name.startswith(f"{path}/") for name in self._files):
                raise SandboxIsADirectoryError(path)
            raise SandboxFileNotFoundError(path)
        return self._files[path]

    async def _list_dir(self, path: str) -> list[SandboxDirEntry]:
        prefix = path.rstrip("/") + "/"
        stamp = datetime(2020, 1, 1, tzinfo=UTC)
        entries: list[SandboxDirEntry] = []
        for name in sorted({under.removeprefix(prefix).split("/")[0] for under in self._paths_under(path)}):
            entry = await self._stat(prefix + name)
            assert entry is not None
            kind = "dir" if entry.kind == "directory" else "file"
            size = len(self._files.get(prefix + name, b""))
            entries.append(SandboxDirEntry(name=name, kind=kind, bytes=size, modified_at=stamp))
        return entries

    def _paths_under(self, path: str) -> list[str]:
        """Every path stored under the directory ``path``, each directory above one among them."""
        prefix = path.rstrip("/") + "/"
        found: set[str] = set()
        for stored in (*self._files, *self._links, *self._members):
            while stored.startswith(prefix) and stored not in found:
                found.add(stored)
                stored = posixpath.dirname(stored)
        return sorted(found)

    async def _put_directory(self, path: str, tar_stream: bytes, *, existing_directory: str) -> None:
        """Each member lands as it is at its name under ``path``, in place of what is there."""
        with tarfile.open(fileobj=io.BytesIO(tar_stream), mode="r:") as archive:
            for member in archive.getmembers():
                landing = await self._landing(path, member.name)
                if member.isdir():
                    self._members[landing] = member
                    continue
                content = b""
                if member.isfile():
                    extracted = archive.extractfile(member)
                    assert extracted is not None
                    content = extracted.read()
                for held in (self._files, self._links, self._members):
                    held.pop(landing, None)
                if member.issym():
                    self._links[landing] = member.linkname
                else:
                    self._members[landing] = member
                    if not member.isfifo():
                        self._files[landing] = content

    async def _landing(self, directory: str, name: str) -> str:
        """The path of ``name`` under ``directory``, each link above its last component followed."""
        parent, last = posixpath.split(posixpath.normpath(posixpath.join(directory, name)))
        if parent == posixpath.dirname(self.workspace_path):
            return self.workspace_path
        return posixpath.join((await walk_workspace_path(parent, root=self.workspace_path, stat=self._stat)).path, last)

    async def _get_directory(self, path: str) -> bytes:
        stream = io.BytesIO()
        first_names: dict[str, str] = {}
        with tarfile.open(fileobj=stream, mode="w") as archive:
            for stored in (path, *self._paths_under(path)):
                name = "." if stored == path else f"./{posixpath.relpath(stored, path)}"
                held = self._members.get(stored)
                member = tarfile.TarInfo(name)
                content = b""
                if stored in self._links:
                    member.type, member.linkname = tarfile.SYMTYPE, self._links[stored]
                elif stored in self._files:
                    shared = held.linkname if held is not None and held.islnk() else stored
                    if shared in first_names:
                        member.type, member.linkname = tarfile.LNKTYPE, first_names[shared]
                    else:
                        first_names[shared] = name
                        content = self._files[stored]
                        member.size = len(content)
                else:
                    member.type = tarfile.DIRTYPE if held is None else held.type
                if member.issym():
                    member.mode = 0o777
                elif held is not None:
                    member.mode = held.mode
                elif member.isdir():
                    member.mode = 0o755
                archive.addfile(member, io.BytesIO(content))
        return stream.getvalue()


class FakeSandbox(ManagedSandbox):
    """The in-memory provider. Records the spec each create received so a test can assert the
    chokepoint's isolation and label resolution.

    It offers every facet but the egress allow-list, the resource caps where ``reject_caps`` is off, each cap
    refused with ``cap_refusal`` where that is set;
    a session reaches what its rule list accepts, written at its create and
    rewritten at each apply of a reach. A session's compute is its entry in ``objects``, by the id its ref names,
    and its runtime session its entry in ``sessions``; a persistent key's disks are its workspace
    file map and its home map, both kept across a sleep and a reap until their removal; an
    ephemeral session's one disk dies with its compute. ``orphans`` are computes it lists that no
    session of its own made. A peer (:meth:`peer`) is a second worker over the same hosting layer:
    it shares the computes, the disks and the prepared environments.
    """

    # Seam so a non-conformant variant can inject a misbehaving session.
    session_cls: ClassVar[type[FakeSandboxSession]] = FakeSandboxSession

    def __init__(
        self,
        *,
        reject_caps: bool = True,
        cap_refusal: str | None = None,
        supports_persistent: bool = True,
        ephemeral_persists: bool = False,
        orphans: Sequence[ListedCompute] = (),
        hosting: FakeSandbox | None = None,
        settings: SandboxSettings | None = None,
    ) -> None:
        super().__init__(settings=settings)
        self.reject_caps = reject_caps
        self.cap_refusal = cap_refusal
        self.supports_persistent = supports_persistent
        self.ephemeral_persists = ephemeral_persists
        self.clock = datetime(2020, 1, 1, tzinfo=UTC)
        # Every primitive that changes something and every exec, each by its name and what it was run on.
        self.acts: list[tuple[str, object]] = []
        self.created_specs: list[SandboxSessionSpec] = []
        self.created_rows: list[SessionRow] = []
        # The prepared environment each create, then each materialisation, was handed.
        self.created_environments: list[ReadyEnvironment | None] = []
        self.materialised_environments: list[ReadyEnvironment | None] = []
        self.prepare_calls = 0
        self.prepare_isolations: list[SandboxIsolation] = []
        # Every reach applied, and the rows each apply answers did not take it.
        self.applied_reaches: list[ReachPolicy] = []
        self.untaken_rows: list[str] = []
        self._counter = 0
        if hosting is None:
            self.orphans = list(orphans)
            self.objects: dict[str, ListedCompute] = {}
            self.homes: dict[str, dict[str, bytes]] = {}
            self.prepared: dict[str, str] = {}
            # The packages of each prepared environment, by the mount its prepare returned.
            self.mounted: dict[str, PreparedEnvironment] = {}
            self._persistent: dict[str, dict[str, bytes]] = {}
            self.sessions: dict[str, FakeSandboxSession] = {}
        else:
            self.orphans = hosting.orphans
            self.objects = hosting.objects
            self.homes = hosting.homes
            self.prepared = hosting.prepared
            self.mounted = hosting.mounted
            self._persistent = hosting._persistent
            self.sessions = hosting.sessions

    def peer(self) -> FakeSandbox:
        """A second worker over this fake's hosting layer, built as this one is."""
        return type(self)(
            reject_caps=self.reject_caps,
            cap_refusal=self.cap_refusal,
            supports_persistent=self.supports_persistent,
            ephemeral_persists=self.ephemeral_persists,
            hosting=self,
            settings=self._sandbox_settings_override,
        )

    def objects_of(self, workspace_key: str) -> list[ListedCompute]:
        """The computes the hosting layer holds for ``workspace_key``, in the order they were made."""
        return [obj for obj in self.objects.values() if obj.workspace_key == workspace_key]

    def computes_under_the_name_of(self, workspace_key: str, durability: str) -> list[ListedCompute]:
        """The computes a create of ``durability`` on ``workspace_key`` meets as a conflict on its name.

        Every compute of a key stands under the key's name.
        """
        return self.objects_of(workspace_key)

    def disks_of(self, workspace_key: str) -> tuple[dict[str, bytes], dict[str, bytes]]:
        """The workspace's and the home's file maps of a persistent ``workspace_key``."""
        return self._persistent[workspace_key], self.homes[workspace_key]

    async def describe(self, row: SessionRow) -> str:
        """The hosting layer's account of the objects of ``row``'s key: each listed object and its command lines."""
        objects = self.objects_of(row.workspace_key)
        if not objects:
            raise AssertionError(f"the fake's hosting layer shows no object for workspace {row.workspace_key}")
        return "\n".join(
            f"{obj!r}\n" + "\n".join(self.sessions[str(obj.provider_ref["id"])].command_lines) for obj in objects
        )

    def _now(self) -> datetime:
        return self.clock

    def dispatch_settings(self) -> SandboxDispatchSettings:
        """The kit-declared dispatch defaults."""
        return SandboxDispatchSettings()

    @property
    def facets(self) -> ProviderCapabilities:
        """The facets this fake offers."""
        return ProviderCapabilities(
            tiers=frozenset({"none", "internal", "egress"}),
            isolation=frozenset({"none", "container", "vm"}),
            caps=not self.reject_caps,
            create_env=True,
            disk_classes=True,
            environment=SandboxEnvironmentCapability(form="directory", custom_image=True),
        )

    async def capabilities(self) -> ProviderCapabilities:
        return self.facets

    async def refuse_unheld_caps(self, *, cpu: float | None, memory_mb: int | None) -> None:
        if self.cap_refusal is not None and (cpu is not None or memory_mb is not None):
            raise SandboxSpecRejectedError(self.cap_refusal)
        await super().refuse_unheld_caps(cpu=cpu, memory_mb=memory_mb)

    def _disk_maps(self, disk: SandboxDisk) -> dict[str, dict[str, bytes]]:
        """The file maps of every key's ``disk``."""
        return self._persistent if disk == "workspace" else self.homes

    async def _ready_for_disks(self, spec: SandboxSessionSpec) -> None:
        if not self.supports_persistent:
            raise SandboxSpecRejectedError("provider has no durable storage")

    async def _disk_stands(self, workspace_key: str, disk: SandboxDisk) -> bool:
        return workspace_key in self._disk_maps(disk)

    async def _make_disk(self, workspace_key: str, disk: SandboxDisk, spec: SandboxSessionSpec) -> bool:
        self.acts.append(("make disk", (workspace_key, disk)))
        self._disk_maps(disk).setdefault(workspace_key, {})
        return True

    async def _create_compute(
        self,
        row: SessionRow,
        spec: SandboxSessionSpec,
        way_host_addresses: Sequence[str],
        environment: ReadyEnvironment | None,
        renew: ClaimRenewal,
    ) -> ProviderRef:
        key = row.workspace_key
        self.created_specs.append(spec)
        self.created_rows.append(row)
        self.created_environments.append(environment)
        home: dict[str, bytes] = {}
        if spec.durability == "persistent":
            for disk in SANDBOX_DISKS:
                if key not in self._disk_maps(disk):
                    raise SandboxDiskGoneError(disk)
            files, home = self.disks_of(key)
        else:
            # A broken variant may share the map for an ephemeral session too, so the suite catches it.
            files = self._persistent.setdefault(key, {}) if self.ephemeral_persists else {}
        leftovers = self.computes_under_the_name_of(key, spec.durability)
        if leftovers:
            await renew()
        for leftover in leftovers:
            await self._destroy_compute(leftover.provider_ref)
        compute_id = f"sess-{id(self)}-{self._counter}"
        self._counter += 1
        self.acts.append(("create compute", compute_id))
        ref: ProviderRef = {"id": compute_id}
        self.objects[compute_id] = ListedCompute(
            workspace_key=key, durability=spec.durability, row_id=row.id, provider_ref=ref
        )
        self.sessions[compute_id] = self.session_cls(
            sandbox=self,
            session_id=compute_id,
            workspace_key=key,
            durability=spec.durability,
            home_path=spec.home_path,
            files=files,
            home=home,
            network=FakeSessionNetwork(
                spec.network,
                tuple(way_host_addresses),
                self._session_rules(spec.network, way_host_addresses, reach_in_force()),
            ),
        )
        return ref

    def _session_rules(
        self, tier: SandboxNetwork, way_host_addresses: Sequence[str], reach: ReachPolicy
    ) -> list[NetfilterRule]:
        """The rule list a compute of ``tier`` holds under ``reach``, with its own way hosts'."""
        return session_rules(tier, way_host_addresses, reach, self.sandbox_settings().internal_cidrs)

    async def _session(self, provider_ref: ProviderRef, row: SessionRow) -> ManagedSandboxSession:
        return self.sessions[str(provider_ref["id"])]

    async def _materialise_environment(
        self,
        provider_ref: ProviderRef,
        spec: SandboxSessionSpec,
        environment: ReadyEnvironment | None,
        renew: ClaimRenewal,
    ) -> None:
        self.acts.append(("materialise", provider_ref["id"]))
        self.materialised_environments.append(environment)

    async def _destroy_compute(self, provider_ref: ProviderRef) -> bool:
        compute_id = str(provider_ref["id"])
        self.acts.append(("destroy compute", compute_id))
        orphan = next((obj for obj in self.orphans if obj.provider_ref == provider_ref), None)
        if orphan is not None:
            self.orphans.remove(orphan)
            return True
        if self.objects.pop(compute_id, None) is None:
            return False
        await self.sessions[compute_id].end()
        return True

    async def _list_objects(self) -> list[ProviderObject]:
        return [
            *self.objects.values(),
            *self.orphans,
            *(ListedEnvironment(cache_key=cache_key) for cache_key in self.prepared),
        ]

    async def _remove_disk(self, workspace_key: str, disk: SandboxDisk) -> None:
        self.acts.append(("remove disk", (workspace_key, disk)))
        self._disk_maps(disk).pop(workspace_key, None)

    async def _prepare_environment(
        self, definition: PreparedEnvironment, cache_key: str, renew: ClaimRenewal, *, isolation: SandboxIsolation
    ) -> ReadyEnvironment:
        self.prepare_calls += 1
        self.prepare_isolations.append(isolation)
        ref = f"fake-env-{len(self.prepared)}"
        self.prepared[cache_key] = ref
        mount = f"/opt/{ref}"
        self.mounted[mount] = definition
        return ReadyEnvironment(mount=mount, provider_ref={"environment": ref})

    async def _environment_stands(self, cache_key: str, environment: ReadyEnvironment) -> bool:
        return cache_key in self.prepared

    async def _remove_environment(self, cache_key: str) -> None:
        ref = self.prepared.pop(cache_key, None)
        if ref is not None:
            self.mounted.pop(f"/opt/{ref}", None)

    def package_command(self, command: str, path: str) -> ExecResult | None:
        """The run of ``command`` where it is a prepared environment's package: found only on ``path``."""
        entries = path.split(":")
        named = False
        for mount, definition in self.mounted.items():
            venv_bin, node_bin = path_entries(mount)
            for entry, packages in ((venv_bin, definition.packages.pip), (node_bin, definition.packages.npm)):
                if command in packages:
                    named = True
                    if entry in entries:
                        return ExecResult(exit_code=0, stdout=f"{command}\n", stderr="")
        return ExecResult(exit_code=127, stdout="", stderr=f"{command}: not found\n") if named else None

    async def _apply_reach_policy(self, reach: ReachPolicy) -> list[str]:
        self.applied_reaches.append(reach)
        for compute_id in self.objects:
            network = self.sessions[compute_id].network
            network.rules = self._session_rules(network.tier, network.way_host_addresses, reach)
        return list(self.untaken_rows)


class NetworkSandbox(FakeSandbox):
    """A fake that enforces the allow-list, and whose ``internal`` tier reaches the network the setting states."""

    @property
    def facets(self) -> ProviderCapabilities:
        return super().facets.model_copy(update={"egress_allow_list": True, "internal_cidrs": True})


def on_the_private_network[S: FakeSandbox](sandbox_cls: type[S], **kwargs: Any) -> S:
    """A provider of ``sandbox_cls`` stating the deployment's private network, :data:`INTERNAL_CIDRS`."""
    return sandbox_cls(settings=SandboxSettings(internal_cidrs=INTERNAL_CIDRS), **kwargs)


class VerbLackingSession(FakeSandboxSession):
    """A session of a provider that lacks the directory verbs and ``list_dir``: the base's refusals stand."""

    _put_directory = ManagedSandboxSession._put_directory
    _get_directory = ManagedSandboxSession._get_directory
    _list_dir = ManagedSandboxSession._list_dir


class VerbLackingSandbox(FakeSandbox):
    """A provider that lacks every refusable verb: the removal of disks, prepared environments and the
    directory verbs keep the base's refusals."""

    session_cls: ClassVar[type[FakeSandboxSession]] = VerbLackingSession
    _remove_disk = ManagedSandbox._remove_disk
    _prepare_environment = ManagedSandbox._prepare_environment
    _environment_stands = ManagedSandbox._environment_stands
    _remove_environment = ManagedSandbox._remove_environment

    @property
    def facets(self) -> ProviderCapabilities:
        return super().facets.model_copy(update={"environment": None})


class EphemeralOwnNameSandbox(FakeSandbox):
    """A provider that names each ephemeral compute its own and a persistent one by its key.

    An ephemeral create meets no conflict on its name, so a compute left on its key stands beside its session.
    """

    def computes_under_the_name_of(self, workspace_key: str, durability: str) -> list[ListedCompute]:
        if durability == "ephemeral":
            return []
        return [obj for obj in self.objects_of(workspace_key) if obj.durability == "persistent"]


class AlteringFileSession(FakeSandboxSession):
    """A session whose ``_get_file`` answers a stored file with a byte appended."""

    async def _get_file(self, path: str) -> bytes:
        return await super()._get_file(path) + b"~"


class AlteringFileSandbox(FakeSandbox):
    session_cls: ClassVar[type[FakeSandboxSession]] = AlteringFileSession


class ReadFailingSession(FakeSandboxSession):
    """A session whose ``_get_file`` fails with a failure other than a missing file."""

    async def _get_file(self, path: str) -> bytes:
        raise SandboxError("the read failed")


class ReadFailingSandbox(FakeSandbox):
    session_cls: ClassVar[type[FakeSandboxSession]] = ReadFailingSession


class PhantomFileSession(FakeSandboxSession):
    """A session that answers a file where nothing is, and reads it as bytes."""

    async def _stat(self, path: str) -> PathEntry | None:
        return await super()._stat(path) or PathEntry("file", None)

    async def _get_file(self, path: str) -> bytes:
        try:
            return await super()._get_file(path)
        except SandboxError:
            return b"phantom"


class PhantomFileSandbox(FakeSandbox):
    session_cls: ClassVar[type[FakeSandboxSession]] = PhantomFileSession


class EmptyListingSession(FakeSandboxSession):
    """A session whose ``_list_dir`` lists nothing."""

    async def _list_dir(self, path: str) -> list[SandboxDirEntry]:
        return []


class EmptyListingSandbox(FakeSandbox):
    session_cls: ClassVar[type[FakeSandboxSession]] = EmptyListingSession


class EmptyDirectorySession(FakeSandboxSession):
    """A session whose directory get answers a tar stream with no member."""

    async def _get_directory(self, path: str) -> bytes:
        return tar_of()


class EmptyDirectorySandbox(FakeSandbox):
    session_cls: ClassVar[type[FakeSandboxSession]] = EmptyDirectorySession


class CommandFailingSession(FakeSandboxSession):
    """A session whose one-shot exec of its provider's ``failing_command`` exits 1."""

    async def _run(
        self,
        argv: Sequence[str],
        *,
        cwd: str,
        env: dict[str, str],
        stdin: bytes,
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

    async def session_info(self, session_id: str) -> SandboxSessionInfo:
        info = await super().session_info(session_id)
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


# The fake's template: a package per list a directory form installs, each run by the name of its command.
FAKE_ENVIRONMENT_TEMPLATE = EnvironmentTemplate(
    definition=PreparedEnvironment(
        base_image="fake:image",
        packages=PreparedEnvironmentPackages(pip=["conf-pip-tool"], npm=["conf-npm-tool"]),
        home_path="/home/conformance",
    ),
    probes=(("conf-pip-tool",), ("conf-npm-tool",)),
)


def fake_config(sandbox: FakeSandbox, **fields: Any) -> SandboxConformanceConfig:
    """The conformance config of ``sandbox``: its peers share its hosting layer, its facets and reader are its own."""
    fields.setdefault("environment_template", FAKE_ENVIRONMENT_TEMPLATE)
    return SandboxConformanceConfig(
        image="fake:image",
        make_peer=sandbox.peer,
        describe=sandbox.describe,
        redis_url="redis://ledger.test:6379/0",
        supports=sandbox.facets,
        **fields,
    )


def network_probe_config(sandbox: FakeSandbox) -> SandboxConformanceConfig:
    """The conformance config of ``sandbox`` giving the fake network's probe, :data:`NETWORK_PROBE`."""
    return fake_config(sandbox, network_probe=NETWORK_PROBE)


# The config the kit's tests run a check under that needs neither a peer nor the hosting layer's account.
FAKE_CONFORMANCE_CONFIG = fake_config(FakeSandbox())


def session_spec(**fields: Any) -> SandboxSessionSpec:
    """An ephemeral ``egress`` spec on the fake's image under the key ``ws``, ``fields`` set over it."""
    spec: dict[str, Any] = {
        "image": "fake:image",
        "workspace_key": "ws",
        "durability": "ephemeral",
        "network": "egress",
        "ttl_seconds": 300,
        "home_path": "/home/user",
    }
    spec.update(fields)
    return SandboxSessionSpec(**spec)


def permissive_sandbox_of(session_cls: type[FakeSandboxSession]) -> FakeSandbox:
    """A fake provider whose sessions are ``session_cls``, its permissive policy bound."""
    sandbox_cls: type[FakeSandbox] = type(
        f"{session_cls.__name__}Sandbox", (FakeSandbox,), {"session_cls": session_cls}
    )
    return with_permissive_policy(sandbox_cls())


def permissive_sandbox_handing(handle_cls: type[KitSandboxSession]) -> FakeSandbox:
    """A fake provider that hands out each session as a ``handle_cls``, its permissive policy bound."""

    class _Handing(FakeSandbox):
        async def create_session(self, spec: SandboxSessionSpec) -> KitSandboxSession:
            session = await super().create_session(spec)
            return handle_cls(sandbox=self, row=await self.read_session(session.id), policy=session.policy)

    return with_permissive_policy(_Handing())
