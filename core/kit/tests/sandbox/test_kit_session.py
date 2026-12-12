"""The kit session: the bounds, the path walk, the containment and the marker it holds, and its reader's refusals."""

from __future__ import annotations

import asyncio
import io
import tarfile
from collections.abc import Awaitable, Callable

import pytest
from tai42_contract.sandbox import (
    SESSION_MARKER_NAME,
    ExecResult,
    SandboxError,
    SandboxFileNotFoundError,
    SandboxIsADirectoryError,
    SandboxNotATarStreamError,
    SandboxPathOutsideWorkspaceError,
    SandboxPlatformPathError,
    SandboxPutFileBoundError,
    SandboxRefusedError,
    SandboxSession,
    SandboxSessionNotHeldError,
    SandboxVerbNotSupportedError,
)

from tai42_kit.sandbox import KitSandboxSession, kit_session, permissive_policy
from tai42_kit.sandbox.conformance_harness import (
    delayed,
    held_runtime,
    overridden_settings,
    tar_of,
    with_permissive_policy,
    wrapped_primitive,
)
from tai42_kit.sandbox.session import PathEntry
from tai42_kit.time_testing import in_virtual_time, poll_until, wait_reached

from .fakes import FakeSandbox, VerbLackingSandbox, session_spec


async def _session(key: str) -> tuple[FakeSandbox, KitSandboxSession]:
    sandbox = with_permissive_policy(FakeSandbox())
    return sandbox, await sandbox.create_session(session_spec(workspace_key=key))


async def _plant_marker(session: KitSandboxSession) -> None:
    runtime = held_runtime(session)
    await runtime.put_file(
        f"{session.workspace_path}/{SESSION_MARKER_NAME}", b"the-key\n", existing_directory=session.workspace_path
    )


async def test_a_put_past_the_bound_is_refused_before_it_starts() -> None:
    sandbox, session = await _session("bound")
    with overridden_settings(sandbox, put_file_max_bytes=2):
        with pytest.raises(SandboxPutFileBoundError, match="put_file of 3 bytes is refused"):
            await session.put_file("f.txt", b"abc")
        await session.put_file("f.txt", b"ab")
    assert await session.get_file("f.txt") == b"ab"


@pytest.mark.parametrize("path", ["../out.txt", "/etc/passwd", "/ws/bound/../other/x"])
async def test_a_path_outside_the_workspace_is_refused_on_every_files_verb(path: str) -> None:
    _, session = await _session("bound")
    for call in (session.put_file(path, b"x"), session.get_file(path), session.list_dir(path)):
        with pytest.raises(SandboxPathOutsideWorkspaceError):
            await call


@pytest.mark.parametrize("path", [SESSION_MARKER_NAME, f"./{SESSION_MARKER_NAME}", f"dir/../{SESSION_MARKER_NAME}"])
async def test_a_put_and_a_get_at_the_marker_are_refused_with_the_one_text(path: str) -> None:
    _, session = await _session("marker")
    await _plant_marker(session)
    for call in (session.put_file(path, b"forged"), session.get_file(path)):
        with pytest.raises(SandboxPlatformPathError, match=f"^path {path} is the platform's$"):
            await call


async def test_a_directory_put_carrying_the_marker_as_an_entry_is_refused_and_lands_nothing() -> None:
    _, session = await _session("marker-tar")
    with pytest.raises(SandboxPlatformPathError, match=r"^path \. is the platform's$"):
        await session.put_file(
            ".", tar_of(("file", "kept.txt", b"x"), ("file", SESSION_MARKER_NAME, b"x")), directory=True
        )
    with pytest.raises(SandboxPlatformPathError, match=r"^path sub is the platform's$"):
        await session.put_file("sub", tar_of(("file", f"../{SESSION_MARKER_NAME}", b"x")), directory=True)
    names = {entry.name for entry in await session.list_dir(".")}
    assert "kept.txt" not in names


async def test_the_marker_is_in_no_listing_and_no_directory_get_of_the_root() -> None:
    _, session = await _session("marker-hidden")
    await _plant_marker(session)
    await session.put_file("seen.txt", b"seen")
    await session.put_file("sub/inner.txt", b"inner")

    assert {entry.name for entry in await session.list_dir(".")} == {"seen.txt", "sub"}
    with tarfile.open(fileobj=io.BytesIO(await session.get_file(".", directory=True))) as archive:
        assert sorted(member.name for member in archive.getmembers()) == ["seen.txt", "sub/inner.txt"]
    with tarfile.open(fileobj=io.BytesIO(await session.get_file("sub", directory=True))) as archive:
        assert [member.name for member in archive.getmembers()] == ["inner.txt"]


async def test_through_a_link_to_the_root_the_marker_is_in_no_listing_no_directory_get_and_no_directory_put() -> None:
    _, session = await _session("marker-link")
    await _plant_marker(session)
    await session.put_file("seen.txt", b"seen")
    await session.exec(["ln", "-s", ".", "rootlink"], timeout_seconds=5)

    assert {entry.name for entry in await session.list_dir("rootlink")} == {"seen.txt"}
    with tarfile.open(fileobj=io.BytesIO(await session.get_file("rootlink", directory=True))) as archive:
        assert [member.name for member in archive.getmembers()] == ["seen.txt"]
    with pytest.raises(SandboxPlatformPathError, match=r"^path rootlink is the platform's$"):
        await session.put_file(
            "rootlink", tar_of(("file", "kept.txt", b"x"), ("file", SESSION_MARKER_NAME, b"x")), directory=True
        )
    assert "kept.txt" not in {entry.name for entry in await session.list_dir(".")}


async def test_a_directory_read_as_a_file_is_refused_naming_the_caller_s_path() -> None:
    _, session = await _session("a-directory")
    await session.put_file("sub/inner.txt", b"inner")
    with pytest.raises(SandboxIsADirectoryError, match=r"^path 'sub' is a directory$") as refused:
        await session.get_file("sub")
    assert refused.value.path == "sub"


async def test_a_link_to_the_marker_is_refused_as_the_marker_naming_the_caller_s_path() -> None:
    _, session = await _session("a-link")
    await _plant_marker(session)
    await session.exec(["ln", "-s", SESSION_MARKER_NAME, "mark"], timeout_seconds=5)
    with pytest.raises(SandboxPlatformPathError, match=r"^path mark is the platform's$") as refused:
        await session.get_file("mark")
    assert refused.value.path == "mark"


async def test_a_put_at_a_directory_is_refused_by_its_class_and_writes_nothing() -> None:
    _, session = await _session("put-at-a-directory")
    await session.put_file("sub/inner.txt", b"inner")
    with pytest.raises(SandboxIsADirectoryError, match=r"^path 'sub' is a directory$"):
        await session.put_file("sub", b"x")
    assert await session.get_file("sub/inner.txt") == b"inner"


@pytest.mark.parametrize("directory", [False, True], ids=["file", "tar"])
async def test_a_put_under_a_file_is_refused(directory: bool) -> None:
    _, session = await _session("under-a-file")
    await session.put_file("afile", b"x")
    body = tar_of(("file", "kept.txt", b"x")) if directory else b"y"
    with pytest.raises(SandboxRefusedError, match=r"^path 'afile/inner' lies under a file$"):
        await session.put_file("afile/inner", body, directory=directory)
    assert await session.get_file("afile") == b"x"


async def test_a_directory_verb_at_a_file_is_refused() -> None:
    _, session = await _session("not-a-directory")
    await session.put_file("afile", b"x")
    calls: list[Callable[[], Awaitable[object]]] = [
        lambda: session.put_file("afile", tar_of(("file", "kept.txt", b"x")), directory=True),
        lambda: session.get_file("afile", directory=True),
        lambda: session.list_dir("afile"),
    ]
    for call in calls:
        with pytest.raises(SandboxRefusedError, match=r"^path 'afile' is not a directory$"):
            await call()
    assert await session.get_file("afile") == b"x"


@pytest.mark.parametrize(
    ("path", "refusal"),
    [("afile/inner", "lies under a file"), ("afile", "is not a directory")],
    ids=["under-a-file", "not-a-directory"],
)
async def test_a_directory_put_at_a_bad_path_is_refused_before_its_body_is_scanned(
    monkeypatch: pytest.MonkeyPatch, path: str, refusal: str
) -> None:
    _, session = await _session("bad-path-unscanned")
    await session.put_file("afile", b"x")
    scanned: list[bytes] = []
    monkeypatch.setattr(kit_session, "check_tar_stream", scanned.append)
    with pytest.raises(SandboxRefusedError, match=f"^path '{path}' {refusal}$"):
        await session.put_file(path, tar_of(("file", "kept.txt", b"x")), directory=True)
    assert scanned == []


@pytest.mark.parametrize("directory", [False, True], ids=["file", "tar"])
async def test_a_get_or_a_listing_where_nothing_is_is_a_miss(directory: bool) -> None:
    _, session = await _session("a-miss")
    with pytest.raises(SandboxFileNotFoundError, match=r"^sandbox file 'absent' not found$"):
        await session.get_file("absent", directory=directory)
    with pytest.raises(SandboxFileNotFoundError, match=r"^sandbox file 'absent' not found$"):
        await session.list_dir("absent")


@pytest.mark.parametrize("path", ["absent", "afile", "afile/inner"])
async def test_a_verb_the_provider_lacks_is_refused_before_its_path_is_walked(
    path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = with_permissive_policy(VerbLackingSandbox())
    session = await sandbox.create_session(session_spec(workspace_key="lacking"))
    await session.put_file("afile", b"x")
    runtime = held_runtime(session)
    asked: list[str] = []
    answered = runtime.stat_path

    async def counted(at: str) -> PathEntry | None:
        asked.append(at)
        return await answered(at)

    monkeypatch.setattr(runtime, "stat_path", counted)
    calls: dict[str, Callable[[], Awaitable[object]]] = {
        "list_dir": lambda: session.list_dir(path),
        "get_file(directory=True)": lambda: session.get_file(path, directory=True),
        "put_file(directory=True)": lambda: session.put_file(path, tar_of(("file", "kept.txt", b"x")), directory=True),
    }
    for verb, call in calls.items():
        with pytest.raises(SandboxVerbNotSupportedError) as refused:
            await call()
        assert (refused.value.verb, refused.value.provider) == (verb, "VerbLackingSandbox")
    assert asked == []


async def test_a_put_and_a_get_at_a_looping_link_are_refused_as_following_too_many_links() -> None:
    _, session = await _session("a-loop")
    await session.exec(["ln", "-s", "b", "a"], timeout_seconds=5)
    await session.exec(["ln", "-s", "a", "b"], timeout_seconds=5)
    calls: list[Callable[[], Awaitable[object]]] = [lambda: session.put_file("a", b"x"), lambda: session.get_file("a")]
    for call in calls:
        with pytest.raises(SandboxRefusedError, match=r"^path 'a' follows too many symbolic links$"):
            await call()


async def test_a_file_verb_at_another_kind_than_a_regular_file_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    _, session = await _session("another-kind")
    runtime = held_runtime(session)
    pipe = f"{session.workspace_path}/pipe"
    answered = runtime.stat_path

    async def a_pipe(path: str) -> PathEntry | None:
        return PathEntry("other", None) if path == pipe else await answered(path)

    monkeypatch.setattr(runtime, "stat_path", a_pipe)
    for call in (session.get_file("pipe"), session.put_file("pipe", b"x")):
        with pytest.raises(SandboxRefusedError, match=r"^path 'pipe' is not a regular file$"):
            await call


async def test_a_relative_cwd_resolves_through_its_links_and_an_absolute_one_runs_as_given() -> None:
    _, session = await _session("cwd")
    await session.put_file("real/inner.txt", b"x")
    await session.exec(["ln", "-s", "real", "reallink"], timeout_seconds=5)
    for cwd, expected in (
        (None, session.workspace_path),
        ("reallink", f"{session.workspace_path}/real"),
        ("/elsewhere", "/elsewhere"),
    ):
        result = await session.exec(["pwd"], cwd=cwd, timeout_seconds=5)
        assert result.stdout == f"{expected}\n"


async def test_a_relative_cwd_through_a_link_out_of_the_workspace_is_refused_on_either_exec() -> None:
    _, session = await _session("cwd-out")
    await session.exec(["ln", "-s", "/", "outside"], timeout_seconds=5)
    calls: list[Callable[[], Awaitable[object]]] = [
        lambda: session.exec(["pwd"], cwd="outside/etc", timeout_seconds=5),
        lambda: session.exec_start(["pwd"], cwd="outside/etc", timeout_seconds=5),
    ]
    for call in calls:
        with pytest.raises(SandboxPathOutsideWorkspaceError, match=r"^path 'outside/etc' escapes the workspace root "):
            await call()


async def test_a_reader_s_handle_refuses_every_runtime_act_and_touch() -> None:
    sandbox, session = await _session("reader")
    reader = await with_permissive_policy(sandbox.peer()).get_session(session.id)
    refused: list[Callable[[SandboxSession], Awaitable[object]]] = [
        lambda handle: handle.exec(["true"], timeout_seconds=5),
        lambda handle: handle.exec_start(["cat"], timeout_seconds=5),
        lambda handle: handle.put_file("x", b"x"),
        lambda handle: handle.get_file("x"),
        lambda handle: handle.list_dir("."),
        lambda handle: handle.touch(),
    ]
    for act in refused:
        with pytest.raises(
            SandboxSessionNotHeldError, match=f"^sandbox session {session.id} is not held by this worker$"
        ):
            await act(reader)
    assert (await reader.info()).state == "running"


async def test_the_session_carries_the_policy_it_runs_under() -> None:
    sandbox, session = await _session("policy")
    assert session.policy == permissive_policy()
    assert (await with_permissive_policy(sandbox.peer()).get_session(session.id)).policy == permissive_policy()


async def test_a_destroy_kills_every_exec_the_handle_started_and_not_the_ones_its_caller_killed() -> None:
    sandbox, session = await _session("execs")
    running = await session.exec_start(["cat"], timeout_seconds=60)
    stopped = await session.exec_start(["cat"], timeout_seconds=60)
    await stopped.kill()

    await session.destroy()

    items = [item async for item in running.output]
    assert items[-1].exit_code == 0  # pyright: ignore[reportAttributeAccessIssue]
    assert sandbox.held_sessions._held.get(session.id) is None


async def test_a_one_shot_exec_its_session_s_destroy_ends_raises_a_sandbox_error_to_its_caller(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sandbox, session = await _session("ended-exec")
    started = asyncio.Event()

    async def running_until_ended(*_args: object, **_kwargs: object) -> ExecResult:
        started.set()
        await asyncio.Event().wait()
        raise AssertionError("the exec was never ended")

    monkeypatch.setattr(held_runtime(session), "exec", running_until_ended)
    caller = asyncio.create_task(session.exec(["true"], timeout_seconds=60))
    await wait_reached(started, "the exec's start")

    await sandbox.destroy_session(session.id)

    with pytest.raises(SandboxError, match=f"^sandbox session {session.id} ended while its exec ran$"):
        await caller
    assert not caller.cancelled()


@in_virtual_time
async def test_an_end_cancelled_while_a_one_shot_is_slow_to_die_ends_cancelled_and_the_one_shot_still_ends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _sandbox, session = await _session("slow-to-die")
    started = asyncio.Event()

    async def slow_to_die(*_args: object, **_kwargs: object) -> ExecResult:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await asyncio.sleep(0.3)
            raise
        raise AssertionError("the exec was never ended")

    monkeypatch.setattr(held_runtime(session), "exec", slow_to_die)
    caller = asyncio.create_task(session.exec(["true"], timeout_seconds=60))
    await started.wait()
    ender = asyncio.create_task(session.kill_execs())
    await asyncio.sleep(0.1)
    ender.cancel()

    with pytest.raises(asyncio.CancelledError):
        await ender
    assert ender.cancelled()
    with pytest.raises(SandboxError, match=f"^sandbox session {session.id} ended while its exec ran$"):
        await caller


@pytest.mark.parametrize("body", [b"not a tar stream", b""], ids=["garbage", "empty"])
async def test_a_directory_put_that_is_no_tar_stream_is_refused_before_the_runtime_runs(
    monkeypatch: pytest.MonkeyPatch, body: bytes
) -> None:
    _, session = await _session("not-a-tar")
    unpacked: list[str] = []

    async def _unpack_anything(path: str, tar_stream: bytes) -> None:
        unpacked.append(path)

    monkeypatch.setattr(held_runtime(session), "put_directory", _unpack_anything)
    with pytest.raises(SandboxNotATarStreamError, match=r"^the directory transfer is not a tar stream: ") as refused:
        await session.put_file("dir", body, directory=True)
    assert isinstance(refused.value.__cause__, tarfile.TarError)
    assert unpacked == []
    await session.destroy()


@in_virtual_time
async def test_a_file_transfer_past_its_timeout_fails_naming_the_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    sandbox, session = await _session("slow-transfer")
    await session.put_file("note.txt", b"note")
    runtime = held_runtime(session)

    async def slow_get_file(path: str) -> bytes:
        await asyncio.sleep(5)
        return b""

    monkeypatch.setattr(runtime, "get_file", slow_get_file)
    with (
        overridden_settings(sandbox, file_transfer_timeout_seconds=0.05),
        pytest.raises(SandboxError, match=r"get_file of 'note\.txt' exceeded the 0\.05s transfer timeout"),
    ):
        await session.get_file("note.txt")
    await session.destroy()


async def test_a_reader_s_handle_reads_the_row_s_durability_and_workspace_path() -> None:
    sandbox, session = await _session("reader-row")
    reader = await with_permissive_policy(sandbox.peer()).get_session(session.id)

    assert (reader.durability, reader.workspace_path) == ("ephemeral", session.workspace_path)
    await session.destroy()


async def test_a_reader_s_handle_on_a_creating_row_has_no_workspace_path() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    with wrapped_primitive(sandbox, "_create_session_resources", delayed(0.5)):
        create = asyncio.create_task(sandbox.create_session(session_spec(workspace_key="creating")))

        async def listed() -> bool:
            return bool(await sandbox.session_ledger.list_rows())

        await poll_until(listed)
        rows = await sandbox.session_ledger.list_rows()
        reader = await with_permissive_policy(sandbox.peer()).get_session(rows[0].id)
        with pytest.raises(
            SandboxError, match=f"sandbox session {rows[0].id} has no workspace path while it is creating"
        ):
            _ = reader.workspace_path
        session = await create
    await session.destroy()
