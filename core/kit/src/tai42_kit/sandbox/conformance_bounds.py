"""The bound checks of the sandbox conformance suite: the exec output bound, the transfers' two bounds, containment.

Past the exec output bound an exec is killed and its result, or its stream's exit item, carries
``output_truncated`` with the bytes dropped; a transfer past the put-file bound is refused before
it starts and a file verb past the transfer timeout fails there; every file verb's path is contained
in the workspace and the platform's marker is neither served nor written by any of them.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import posixpath
import tarfile
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from typing import Any

from tai42_contract.byte_text import byte_count_text
from tai42_contract.sandbox import (
    SESSION_MARKER_NAME,
    SandboxError,
    SandboxFileNotFoundError,
    SandboxPathOutsideWorkspaceError,
    SandboxPlatformPathError,
    SandboxPutFileBoundError,
    SandboxRefusedError,
    SandboxSession,
    SandboxStreamChunk,
    SandboxStreamExit,
)

from tai42_kit.sandbox.base import ManagedSandbox
from tai42_kit.sandbox.conformance_harness import (
    Primitive,
    SandboxConformanceConfig,
    conformance_spec,
    delayed,
    expect_file_as_put,
    make_symbolic_link,
    overridden_settings,
    runtime_of,
    tar_of,
    wrapped_primitive,
)
from tai42_kit.sandbox.session import ManagedSandboxSession

_BOUND = 16
_OUTPUT = b"x" * 64

# The kill-proof case: a command that writes past the bound, lingers, then marks the workspace.
# Killed at the bound, it returns well before its linger ends and never marks.
_LINGER_SECONDS = 2.0
_LATE_MARKERS = {"one-shot": "bound-late-one-shot", "interactive": "bound-late-interactive"}

# The transfer-timeout case: how long a file verb may take, and how late the provider's transfer primitive runs.
_TRANSFER_TIMEOUT_SECONDS = 0.1
_TRANSFER_LATE_SECONDS = 3.0
_TRANSFER_PRIMITIVES = ("_get_file", "_put_file", "_get_directory", "_put_directory", "_list_dir")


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
                raise AssertionError(
                    f"a one-shot exec dropped {byte_count_text(result.output_bytes_dropped)}, not the rest"
                )
            started = time.monotonic()
            killed = await session.exec(past_bound_argv("one-shot"), timeout_seconds=30)
            if time.monotonic() - started >= _LINGER_SECONDS or not killed.output_truncated:
                raise AssertionError("a one-shot exec past the bound was not killed there")
            if killed.output_bytes_dropped != len(_OUTPUT) - _BOUND:
                raise AssertionError(
                    f"a killed one-shot exec dropped {byte_count_text(killed.output_bytes_dropped)}, not the rest"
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
                if str(refused) != f"a put of {len(_OUTPUT)} bytes passes the bound {_BOUND}":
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


async def check_transfer_timeout(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """The transfer timeout holds over the provider's transfer primitives, and a put that timed out never reaches one.

    Each primitive of a get, a put and a listing, and of their directory forms, starts too late: the verb fails at the
    transfer timeout naming the path, the session serves the next transfer, and the file each put named is as it was.
    """
    session = await sandbox.create_session(conformance_spec(config, workspace_key="conf-transfer-timeout"))
    try:
        await session.put_file("held.txt", b"held")
        verbs: list[tuple[str, str, Callable[[], Awaitable[object]]]] = [
            ("get_file", "transfer of held.txt", lambda: session.get_file("held.txt")),
            ("put_file", "transfer of held.txt", lambda: session.put_file("held.txt", b"late")),
        ]
        if "directory_transfer" not in config.refused_verbs:
            verbs.append(("directory get", "transfer of .", lambda: session.get_file(".", directory=True)))
            stream = tar_of(("file", "held.txt", b"late"))
            verbs.append(("directory put", "transfer of .", lambda: session.put_file(".", stream, directory=True)))
        if "list_dir" not in config.refused_verbs:
            verbs.append(("list_dir", "listing of .", lambda: session.list_dir(".")))
        with (
            overridden_settings(sandbox, file_transfer_timeout_seconds=_TRANSFER_TIMEOUT_SECONDS),
            _late_transfers(sandbox, _TRANSFER_LATE_SECONDS),
        ):
            for verb, act, call in verbs:
                await _expect_timed_out(call(), verb, f"the {act} exceeded its {_TRANSFER_TIMEOUT_SECONDS}s timeout")
        await expect_file_as_put(session, "held.txt", b"held", "a put that timed out changed its file")
    finally:
        await session.destroy()


@contextlib.contextmanager
def _late_transfers(sandbox: ManagedSandbox, seconds: float) -> Iterator[None]:
    """Run the block with each transfer primitive of the runtime sessions ``sandbox`` builds ``seconds`` late.

    A runtime session built twice is made late once, and each is given back its own primitives.
    """
    made_late: list[ManagedSandboxSession] = []
    with contextlib.ExitStack() as given_back:

        def _made_late(build: Primitive) -> Primitive:
            async def _session(*args: Any, **kwargs: Any) -> ManagedSandboxSession:
                runtime: ManagedSandboxSession = await build(*args, **kwargs)
                if not any(late is runtime for late in made_late):
                    made_late.append(runtime)
                    for name in _TRANSFER_PRIMITIVES:
                        given_back.enter_context(wrapped_primitive(runtime, name, delayed(seconds)))
                return runtime

            return _session

        with wrapped_primitive(sandbox, "_session", _made_late):
            yield


async def _expect_timed_out(call: Awaitable[object], verb: str, text: str) -> None:
    try:
        await call
    except SandboxError as failed:
        if isinstance(failed, SandboxRefusedError) or str(failed) != text:
            raise AssertionError(f"a {verb} past the transfer timeout raised another error: {failed!r}") from failed
        return
    raise AssertionError(f"a {verb} past the transfer timeout was not ended there")


async def check_file_path_containment(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """A file verb's path resolving outside the workspace is refused, an absolute one included.

    So is one a symbolic link on it resolves outside the workspace — a link whose target lies under a file there
    included — on a get, a put and a listing, and one whose links loop, on a get and a put, nothing written. A link
    stepping above the workspace and back is judged by the links on its route.
    """
    session = await sandbox.create_session(conformance_spec(config, workspace_key="conf-contain"))
    try:
        for path in ("/etc/passwd", "../escape.txt", f"{session.workspace_path}/../escape.txt"):
            try:
                await session.put_file(path, b"escape")
            except SandboxPathOutsideWorkspaceError:
                continue
            raise AssertionError(f"a file path outside the workspace was not refused: {path!r}")
        for target, link in (("/", "outside"), ("/etc/passwd/x", "outside-under-file")):
            await make_symbolic_link(session, target, link)
            through: dict[str, Callable[[], Awaitable[object]]] = {
                "get_file": lambda link=link: session.get_file(f"{link}/x"),
                "put_file": lambda link=link: session.put_file(f"{link}/x", b"escape"),
            }
            if "list_dir" not in config.refused_verbs:
                through["list_dir"] = lambda link=link: session.list_dir(link)
            for verb, call in through.items():
                failure = f"{verb} through a symbolic link to {target!r} leaving the workspace was not refused"
                try:
                    await call()
                except SandboxPathOutsideWorkspaceError:
                    continue
                except SandboxFileNotFoundError as missing:
                    # A miss is the answer of a walk that stayed inside: the link was not refused.
                    raise AssertionError(failure) from missing
                raise AssertionError(failure)
        await make_symbolic_link(session, "loop-b", "loop-a")
        await make_symbolic_link(session, "loop-a", "loop-b")
        # The put first: the get after it, refused the same, shows the put wrote nothing over the link.
        looping: dict[str, Callable[[], Awaitable[object]]] = {
            "put_file": lambda: session.put_file("loop-a", b"x"),
            "get_file": lambda: session.get_file("loop-a"),
        }
        for verb, call in looping.items():
            await _expect_loop_refused(verb, call)
        await session.put_file(f"{session.workspace_path}/inside.txt", b"inside")
        await expect_file_as_put(
            session, "inside.txt", b"inside", "an absolute path inside the workspace did not resolve there"
        )
        await _check_links_above_the_workspace(session)
    finally:
        await session.destroy()


async def _check_links_above_the_workspace(session: SandboxSession) -> None:
    """A link stepping above the workspace and back is followed, refused where a link outside lies on its route.

    The route may step above the filesystem root too. The link outside is refused whether its own route leads into
    the workspace, under a file there, or round a loop; a refusal holds on a get and a put, nothing written.
    ``inside.txt`` holds ``inside`` in the workspace.
    """
    root = session.workspace_path
    to_the_filesystem_root = "/".join([".."] * (root.count("/") + 1))
    stepping_back = {
        "back-from-the-parent": f"../{posixpath.basename(root)}/inside.txt",
        "back-from-the-filesystem-root": f"{to_the_filesystem_root}{root}/inside.txt",
    }
    for link, target in stepping_back.items():
        await make_symbolic_link(session, target, link)
        await expect_file_as_put(
            session, link, b"inside", f"a link to {target!r}, above the workspace and back, did not resolve there"
        )
    made = await session.exec(["mktemp", "-d"], timeout_seconds=30)
    if made.exit_code != 0:
        raise AssertionError(
            f"a directory outside the workspace could not be made (exit {made.exit_code}): {made.stderr}"
        )
    outside = made.stdout.removesuffix("\n")
    try:
        inside = f"{root}/inside.txt"
        for target, name in (
            (inside, "back"),
            (f"{inside}/y", "under-a-file"),
            ("loop-b", "loop-a"),
            ("loop-a", "loop-b"),
        ):
            await make_symbolic_link(session, target, f"{outside}/{name}")
        for name in ("back", "under-a-file", "loop-a"):
            link = f"through-outside-{name}"
            await make_symbolic_link(session, f"{to_the_filesystem_root}{outside}/{name}", link)
            through: dict[str, Callable[[], Awaitable[object]]] = {
                "get_file": lambda link=link: session.get_file(link),
                "put_file": lambda link=link: session.put_file(link, b"escape"),
            }
            for verb, call in through.items():
                try:
                    await call()
                except SandboxPathOutsideWorkspaceError:
                    continue
                raise AssertionError(f"{verb} through the link outside the workspace {name!r} was not refused")
        await expect_file_as_put(session, "inside.txt", b"inside", "a put through a link outside the workspace wrote")
    finally:
        removed = await session.exec(["rm", "-r", outside], timeout_seconds=30)
        if removed.exit_code != 0:
            raise AssertionError(f"the directory {outside!r} outside the workspace was not removed: {removed.stderr}")


async def _expect_loop_refused(verb: str, call: Callable[[], Awaitable[object]]) -> None:
    """``call``, a ``verb`` of the link ``loop-a`` in a loop of two links, is refused as following too many links."""
    try:
        await call()
    except SandboxRefusedError as refused:
        if str(refused) != "path 'loop-a' follows too many symbolic links":
            raise AssertionError(f"{verb} of a link loop was refused with another text: {refused}") from refused
        return
    raise AssertionError(f"{verb} of a link loop was not refused")


async def check_the_marker_is_the_platform_s(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """The platform's marker is in no listing and no directory get; a put or a get at its path is refused.

    A get through a symbolic link to the marker, and a get or a put through a symbolic link on the path
    that resolves it to the marker, is refused as a get or a put at its path. Through a symbolic link to
    the workspace root, a listing and a directory get carry no marker and a directory put with an entry
    landing at it, however the entry's path reaches it, is refused, as at the root itself.
    """
    session = await sandbox.create_session(conformance_spec(config, workspace_key="conf-marker"))
    try:
        await (await runtime_of(session))._put_file(
            posixpath.join(session.workspace_path, SESSION_MARKER_NAME),
            b"conf-marker\n",
            existing_directory=session.workspace_path,
        )
        await session.put_file("seen.txt", b"seen")
        for at in (SESSION_MARKER_NAME, f"./{SESSION_MARKER_NAME}"):
            await _expect_platform_s(session.get_file(at), at)
            await _expect_platform_s(session.put_file(at, b"forged"), at)
        await make_symbolic_link(session, SESSION_MARKER_NAME, "mark")
        await _expect_platform_s(session.get_file("mark"), "mark")
        await make_symbolic_link(session, ".", "rootlink")
        through = f"rootlink/{SESSION_MARKER_NAME}"
        await _expect_platform_s(session.get_file(through), through)
        await _expect_platform_s(session.put_file(through, b"forged"), through)
        for root in (".", "rootlink"):
            if "list_dir" not in config.refused_verbs:
                names = {entry.name for entry in await session.list_dir(root)}
                if SESSION_MARKER_NAME in names or "seen.txt" not in names:
                    raise AssertionError(f"list_dir of the root as {root!r} showed the marker or hid a file: {names}")
            if "directory_transfer" not in config.refused_verbs:
                await _expect_no_marker_in_the_directory_transfer(session, root)
    finally:
        await session.destroy()


# Tars whose one forged entry lands at the marker when put at the workspace root: by its name, by an
# absolute name, through the workspace's link to the root, through a link an earlier entry made, as a
# symbolic link named with a trailing slash, the extraction stripping it, by itself and through the
# workspace's link to the root.
_FORGED_TARS: dict[str, tuple[tuple[str, str, bytes | str], ...]] = {
    "by name": (("file", SESSION_MARKER_NAME, b"forged"),),
    "by an absolute name": (("file", f"/{SESSION_MARKER_NAME}", b"forged"),),
    "through the workspace's link": (("file", f"rootlink/{SESSION_MARKER_NAME}", b"forged"),),
    "through the tar's link": (("sym", "x", "."), ("file", f"x/{SESSION_MARKER_NAME}", b"forged")),
    "by a name with a trailing slash": (("sym", f"{SESSION_MARKER_NAME}/", "seen.txt"),),
    "through the workspace's link, with a trailing slash": (("sym", f"rootlink/{SESSION_MARKER_NAME}/", "seen.txt"),),
}


async def _expect_no_marker_in_the_directory_transfer(session: SandboxSession, root: str) -> None:
    """A directory transfer at the workspace root as ``root`` neither carries nor writes the marker.

    A directory get carries no marker; a tar put with an entry landing at the marker is refused and leaves
    it as it was; a tar landing beside it lands. A directory get put back where it was taken lands, the
    workspace's link to the marker among it; a symbolic-link entry replacing that link, and a file entry
    replacing the tar's own link to the marker, land in the link's place and leave the marker as it was.
    """
    got = await session.get_file(root, directory=True)
    with tarfile.open(fileobj=io.BytesIO(got)) as archive:
        names = {member.name.removeprefix("./") for member in archive.getmembers()}
    if SESSION_MARKER_NAME in names or "seen.txt" not in names:
        raise AssertionError(f"a directory get of the root as {root!r} carried the marker or lost a file: {names}")
    marker = posixpath.join(session.workspace_path, SESSION_MARKER_NAME)
    kept = await (await runtime_of(session))._get_file(marker)
    for shape, entries in _FORGED_TARS.items():
        try:
            await _expect_platform_s(session.put_file(root, tar_of(*entries), directory=True), root)
        except AssertionError as failed:
            raise AssertionError(f"a tar put at the root as {root!r} with an entry {shape}: {failed}") from failed
        if await (await runtime_of(session))._get_file(marker) != kept:
            raise AssertionError(f"a tar put at the root as {root!r} with an entry {shape} wrote the marker")
    await session.put_file(root, tar_of(("file", "rootlink/other.txt", root.encode())), directory=True)
    await expect_file_as_put(
        session, "other.txt", root.encode(), f"a tar put at the root as {root!r} landing beside the marker did not land"
    )
    await session.put_file(root, got, directory=True)
    put_back = f"a directory get of the root as {root!r} put back wrote the marker or lost a file"
    if await (await runtime_of(session))._get_file(marker) != kept:
        raise AssertionError(put_back)
    await expect_file_as_put(session, "seen.txt", b"seen", put_back)
    await _expect_platform_s(session.get_file("mark"), "mark")
    await session.put_file(root, tar_of(("sym", "mark", "seen.txt")), directory=True)
    relinked = f"a link replacing the link to the marker, put at the root as {root!r}, did not land"
    await expect_file_as_put(session, "mark", b"seen", relinked)
    if await (await runtime_of(session))._get_file(marker) != kept:
        raise AssertionError(relinked)
    await session.put_file(root, tar_of(("sym", "mark", SESSION_MARKER_NAME)), directory=True)
    await _expect_platform_s(session.get_file("mark"), "mark")
    await session.put_file(root, tar_of(("sym", "m", SESSION_MARKER_NAME), ("file", "m", b"mine")), directory=True)
    replaced = f"a file replacing the tar's link to the marker, put at the root as {root!r}, did not land"
    if await (await runtime_of(session))._get_file(marker) != kept:
        raise AssertionError(replaced)
    await expect_file_as_put(session, "m", b"mine", replaced)


async def _expect_platform_s(call: Awaitable[object], path: str) -> None:
    try:
        await call
    except SandboxPlatformPathError as refused:
        if str(refused) != f"path {path} is the platform's":
            raise AssertionError(f"the marker's refusal is not the contract's text: {refused}") from refused
        return
    raise AssertionError(f"a files verb at the marker's path {path!r} was not refused")
