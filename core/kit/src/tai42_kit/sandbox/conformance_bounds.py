"""The bound checks of the sandbox conformance suite: the exec output bound, the put-file bound, containment.

Past the exec output bound an exec is killed and its result, or its stream's exit item, carries
``output_truncated`` with the bytes dropped; a transfer past the put-file bound is refused before
it starts; every file verb's path is contained in the workspace and the platform's marker is
neither served nor written by any of them.
"""

from __future__ import annotations

import asyncio
import io
import posixpath
import tarfile
import time
from collections.abc import AsyncIterator, Awaitable

from tai42_contract.sandbox import (
    SESSION_MARKER_NAME,
    SandboxFileNotFoundError,
    SandboxPathOutsideWorkspaceError,
    SandboxPlatformPathError,
    SandboxPutFileBoundError,
    SandboxSession,
    SandboxStreamChunk,
    SandboxStreamExit,
)

from tai42_kit.sandbox.base import ManagedSandbox
from tai42_kit.sandbox.conformance_harness import (
    SandboxConformanceConfig,
    conformance_spec,
    expect_file_as_put,
    held_runtime,
    overridden_settings,
)

_BOUND = 16
_OUTPUT = b"x" * 64

# The kill-proof case: a command that writes past the bound, lingers, then marks the workspace.
# Killed at the bound, it returns well before its linger ends and never marks.
_LINGER_SECONDS = 2.0
_LATE_MARKERS = {"one-shot": "bound-late-one-shot", "interactive": "bound-late-interactive"}


def past_bound_argv(door: str) -> list[str]:
    """The argv that writes past the bound, lingers, then leaves the ``door`` case's late marker."""
    return ["sh", "-c", f"head -c {len(_OUTPUT)} /dev/zero; sleep {_LINGER_SECONDS:g}; : > {_LATE_MARKERS[door]}"]


def late_marker_probe_argv(door: str) -> list[str]:
    """The argv that exits 0 while the ``door`` case's late marker is absent, 4 once it is there."""
    return ["sh", "-c", f"test -e {_LATE_MARKERS[door]} && exit 4; exit 0"]


async def check_exec_output_bound(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """Output past the bound kills the exec, one-shot and interactive, marked truncated with the bytes dropped."""
    session = await sandbox.create_session(conformance_spec(config, workspace_key="conf-bound"))
    try:
        with overridden_settings(sandbox, exec_output_max_bytes=_BOUND):
            result = await session.exec(["cat"], stdin=_OUTPUT, timeout_seconds=30)
            if not result.output_truncated or len(result.stdout.encode()) != _BOUND:
                raise AssertionError("a one-shot exec's output past the bound was not cut and marked truncated")
            if result.output_bytes_dropped != len(_OUTPUT) - _BOUND:
                raise AssertionError(f"a one-shot exec dropped {result.output_bytes_dropped} bytes, not the rest")
            started = time.monotonic()
            killed = await session.exec(past_bound_argv("one-shot"), timeout_seconds=30)
            if time.monotonic() - started >= _LINGER_SECONDS or not killed.output_truncated:
                raise AssertionError("a one-shot exec past the bound was not killed there")
            if killed.output_bytes_dropped != len(_OUTPUT) - _BOUND:
                raise AssertionError(
                    f"a killed one-shot exec dropped {killed.output_bytes_dropped} bytes, not the rest"
                )
            await _assert_interactive_bound(session)
        await asyncio.sleep(_LINGER_SECONDS + 0.5)
        for door in _LATE_MARKERS:
            probe = await session.exec(late_marker_probe_argv(door), timeout_seconds=30)
            if probe.exit_code != 0:
                raise AssertionError(f"the {door} exec past the bound ran on after it: its late marker exists")
    finally:
        await session.destroy()


async def _assert_interactive_bound(session: SandboxSession) -> None:
    handle = await session.exec_start(["cat"], timeout_seconds=30)
    await handle.write_stdin(_OUTPUT)
    await handle.close_stdin()
    received, exit_item = await _read_to_exit(handle.output)
    if received > _BOUND or exit_item is None or not exit_item.output_truncated:
        raise AssertionError("an interactive exec's output past the bound was not cut and marked truncated")
    if exit_item.output_bytes_dropped < 1:
        raise AssertionError("an interactive exec cut at the bound reported no bytes dropped")
    started = time.monotonic()
    killed = await session.exec_start(past_bound_argv("interactive"), timeout_seconds=30)
    received, exit_item = await _read_to_exit(killed.output)
    await killed.kill()
    if time.monotonic() - started >= _LINGER_SECONDS or exit_item is None or not exit_item.output_truncated:
        raise AssertionError("an interactive exec past the bound was not killed there")


async def _read_to_exit(
    output: AsyncIterator[SandboxStreamChunk | SandboxStreamExit],
) -> tuple[int, SandboxStreamExit | None]:
    received = 0
    exit_item: SandboxStreamExit | None = None
    async for item in output:
        if isinstance(item, SandboxStreamChunk):
            received += len(item.data)
        else:
            exit_item = item
    return received, exit_item


async def check_put_file_bound(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """A transfer past the put-file bound is refused before it starts: nothing lands."""
    session = await sandbox.create_session(conformance_spec(config, workspace_key="conf-put-bound"))
    try:
        with overridden_settings(sandbox, put_file_max_bytes=_BOUND):
            try:
                await session.put_file("big.bin", _OUTPUT)
            except SandboxPutFileBoundError as refused:
                if str(refused) != f"put_file of {len(_OUTPUT)} bytes is refused: the put-file bound is {_BOUND} bytes":
                    raise AssertionError(f"the put-file bound's refusal is not the contract's: {refused}") from refused
            else:
                raise AssertionError("a transfer past the put-file bound was not refused")
        try:
            await session.get_file("big.bin")
        except SandboxFileNotFoundError:
            pass
        else:
            raise AssertionError("a refused transfer left its file")
    finally:
        await session.destroy()


async def check_file_path_containment(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """A file verb's path resolving outside the workspace is refused, an absolute one included."""
    session = await sandbox.create_session(conformance_spec(config, workspace_key="conf-contain"))
    try:
        for path in ("/etc/passwd", "../escape.txt", f"{session.workspace_path}/../escape.txt"):
            try:
                await session.put_file(path, b"escape")
            except SandboxPathOutsideWorkspaceError:
                continue
            raise AssertionError(f"a file path outside the workspace was not refused: {path!r}")
        await session.put_file(f"{session.workspace_path}/inside.txt", b"inside")
        await expect_file_as_put(
            session, "inside.txt", b"inside", "an absolute path inside the workspace did not resolve there"
        )
    finally:
        await session.destroy()


async def check_the_marker_is_the_platform_s(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """The platform's marker is in no listing and no directory get; a put or a get at its path is refused."""
    session = await sandbox.create_session(conformance_spec(config, workspace_key="conf-marker"))
    try:
        await held_runtime(session).put_file(
            posixpath.join(session.workspace_path, SESSION_MARKER_NAME), b"conf-marker\n"
        )
        await session.put_file("seen.txt", b"seen")
        for at in (SESSION_MARKER_NAME, f"./{SESSION_MARKER_NAME}"):
            await _expect_platform_s(session.get_file(at), at)
            await _expect_platform_s(session.put_file(at, b"forged"), at)
        if "list_dir" not in config.refused_verbs:
            names = {entry.name for entry in await session.list_dir(".")}
            if SESSION_MARKER_NAME in names or "seen.txt" not in names:
                raise AssertionError(f"list_dir of the workspace root showed the marker or hid a file: {names}")
        if "directory_transfer" in config.refused_verbs:
            return
        with tarfile.open(fileobj=io.BytesIO(await session.get_file(".", directory=True))) as archive:
            names = {member.name.removeprefix("./") for member in archive.getmembers()}
        if SESSION_MARKER_NAME in names or "seen.txt" not in names:
            raise AssertionError(f"a directory get of the workspace root carried the marker or lost a file: {names}")
        forged = io.BytesIO()
        with tarfile.open(fileobj=forged, mode="w") as archive:
            entry = tarfile.TarInfo(SESSION_MARKER_NAME)
            entry.size = 6
            archive.addfile(entry, io.BytesIO(b"forged"))
        await _expect_platform_s(session.put_file(".", forged.getvalue(), directory=True), SESSION_MARKER_NAME)
    finally:
        await session.destroy()


async def _expect_platform_s(call: Awaitable[object], path: str) -> None:
    try:
        await call
    except SandboxPlatformPathError as refused:
        if str(refused) != f"path {path} is the platform's":
            raise AssertionError(f"the marker's refusal is not the contract's text: {refused}") from refused
        return
    raise AssertionError(f"a files verb at the marker's path {path!r} was not refused")
