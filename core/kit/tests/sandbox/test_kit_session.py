"""The kit session: the bounds, the path walk, the containment and the marker it holds on every worker."""

from __future__ import annotations

import asyncio
import io
import tarfile
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import replace
from typing import Any

import pytest
from tai42_contract.sandbox import (
    SESSION_MARKER_NAME,
    ExecResult,
    SandboxError,
    SandboxExecHandle,
    SandboxExecTimeoutError,
    SandboxFileNotFoundError,
    SandboxIsADirectoryError,
    SandboxNotADirectoryError,
    SandboxNotATarStreamError,
    SandboxPathOutsideWorkspaceError,
    SandboxPlatformPathError,
    SandboxPutFileBoundError,
    SandboxRefusedError,
    SandboxResourceReading,
    SandboxSession,
    SandboxSessionNotFoundError,
    SandboxSessionNotRunningError,
    SandboxStreamChunk,
    SandboxStreamExit,
    SandboxTarMemberOutsideWorkspaceError,
    SandboxVerbNotSupportedError,
)

from tai42_kit.sandbox import KitSandboxSession, kit_session, permissive_policy
from tai42_kit.sandbox.claims import Claim
from tai42_kit.sandbox.conformance_harness import (
    delayed,
    overridden_settings,
    raising,
    runtime_of,
    tar_of,
    with_permissive_policy,
    wrapped_primitive,
)
from tai42_kit.sandbox.session import PathEntry
from tai42_kit.sandbox.tar_stream import tar_members
from tai42_kit.time_testing import in_virtual_time, poll_until

from ..stream_drain import drain  # noqa: TID252 shared across the suite's packages
from .fakes import FakeSandbox, VerbLackingSandbox, session_spec
from .ledger_cases import a_creating_row
from .session_ways import persistent_spec, put_asleep


async def _session(key: str) -> tuple[FakeSandbox, KitSandboxSession]:
    sandbox = with_permissive_policy(FakeSandbox())
    return sandbox, await sandbox.create_session(session_spec(workspace_key=key))


async def _plant_marker(session: KitSandboxSession) -> None:
    runtime = await runtime_of(session)
    await runtime._put_file(
        f"{session.workspace_path}/{SESSION_MARKER_NAME}", b"the-key\n", existing_directory=session.workspace_path
    )


async def test_a_put_past_the_bound_is_refused_before_it_starts() -> None:
    sandbox, session = await _session("bound")
    with overridden_settings(sandbox, put_file_max_bytes=2):
        with pytest.raises(SandboxPutFileBoundError, match=r"^a put of 3 bytes passes the bound 2$"):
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


@pytest.mark.parametrize(
    ("member", "refusal", "text"),
    [
        (("file", "../../out.txt", b"x"), SandboxTarMemberOutsideWorkspaceError, "tar member ../../out.txt leaves"),
        (("file", "/etc/x", b"x"), SandboxTarMemberOutsideWorkspaceError, "tar member /etc/x leaves the workspace"),
        (("file", "outside/x", b"x"), SandboxTarMemberOutsideWorkspaceError, "tar member outside/x leaves"),
        (
            ("hard", "h", "held.txt"),
            SandboxRefusedError,
            "tar member h is a hard link to held.txt, which no file, link or fifo of the tar before it lays",
        ),
    ],
    ids=["stepping-out", "absolute", "through-a-link-out", "a-hard-link-to-the-workspace-s-file"],
)
async def test_a_directory_put_with_a_member_it_refuses_is_refused_before_the_runtime_unpacks_it(
    monkeypatch: pytest.MonkeyPatch, member: tuple[str, str, bytes | str], refusal: type[Exception], text: str
) -> None:
    _, session = await _session("member-out")
    await session.put_file("sub/held.txt", b"held")
    await session.exec(["ln", "-s", "/elsewhere", "sub/outside"], timeout_seconds=5)
    unpacked: list[str] = []

    async def _unpack_anything(path: str, tar_stream: bytes, *, existing_directory: str) -> None:
        unpacked.append(path)

    monkeypatch.setattr(await runtime_of(session), "_put_directory", _unpack_anything)
    with pytest.raises(refusal) as refused:
        await session.put_file("sub", tar_of(("file", "kept.txt", b"x"), member), directory=True)
    assert str(refused.value).startswith(text)
    assert unpacked == []


async def test_a_hard_link_to_a_member_before_it_lands_as_a_file_of_its_own() -> None:
    _, session = await _session("second-name")
    await session.put_file("d", tar_of(("file", "f", b"x"), ("hard", "h", "f")), directory=True)
    assert (await session.get_file("d/f"), await session.get_file("d/h")) == (b"x", b"x")
    got = tar_members(await session.get_file("d", directory=True))
    assert [(member.name, member.type) for member in got if not member.isdir()] == [
        ("./f", tarfile.REGTYPE),
        ("./h", tarfile.REGTYPE),
    ]


async def test_a_directory_put_whose_hard_links_copies_pass_the_bound_is_refused_before_the_runtime_unpacks_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sandbox, session = await _session("copies-bound")
    unpacked: list[str] = []

    async def _unpack_anything(path: str, tar_stream: bytes, *, existing_directory: str) -> None:
        unpacked.append(path)

    monkeypatch.setattr(await runtime_of(session), "_put_directory", _unpack_anything)
    body = b"x" * 20_000
    given = tar_of(("file", "f", body), *(("hard", f"h{n}", "f") for n in range(5)))
    limit = len(given)
    with (
        overridden_settings(sandbox, put_file_max_bytes=limit),
        pytest.raises(SandboxPutFileBoundError) as refused,
    ):
        await session.put_file("d", given, directory=True)
    assert limit < refused.value.size <= limit + len(body) + tarfile.BLOCKSIZE
    assert unpacked == []


async def test_a_hard_link_to_an_earlier_link_leads_no_member_outside() -> None:
    _, session = await _session("moved-away")
    given = tar_of(
        ("dir", "a", None),
        ("dir", "b", None),
        ("file", "b/f", b"f"),
        ("sym", "x", "a"),
        ("sym", "x/f", ".."),
        ("sym", "x", "b"),
        ("file", "h", b"h"),
        ("hard", "h", "x/f"),
        ("file", "h/escaped.txt", b"outside"),
    )
    with pytest.raises(
        SandboxTarMemberOutsideWorkspaceError, match=r"^tar member h/escaped\.txt leaves the workspace$"
    ):
        await session.put_file(".", given, directory=True)
    assert await session.list_dir(".") == []


@pytest.mark.parametrize("keyword", ["path", "linkpath", "size", "GNU.sparse.name", "GNU.sparse.size"])
async def test_a_directory_put_whose_global_header_says_where_or_how_long_its_members_are_is_refused(
    monkeypatch: pytest.MonkeyPatch, keyword: str
) -> None:
    # The engines that unpack a put pass over a global header: they would lay this member at its own name, the marker.
    _, session = await _session("global-header")
    unpacked: list[str] = []

    async def _unpack_anything(path: str, tar_stream: bytes, *, existing_directory: str) -> None:
        unpacked.append(path)

    monkeypatch.setattr(await runtime_of(session), "_put_directory", _unpack_anything)
    header = tarfile.TarInfo.create_pax_global_header({"comment": "x", keyword: "0"})
    with pytest.raises(SandboxRefusedError) as refused:
        await session.put_file(".", header + tar_of(("file", SESSION_MARKER_NAME, b"forged")), directory=True)
    assert str(refused.value) == f"the tar's global header sets {keyword}, which not every unpack reads"
    assert unpacked == []


async def test_a_directory_put_carries_a_global_header_that_names_no_member() -> None:
    _, session = await _session("global-comment")
    header = tarfile.TarInfo.create_pax_global_header({"comment": "0123abcd", "mtime": "1"})
    await session.put_file("d", header + tar_of(("file", "kept.txt", b"kept")), directory=True)
    assert await session.get_file("d/kept.txt") == b"kept"


async def test_a_member_s_runtime_failure_is_the_put_s(monkeypatch: pytest.MonkeyPatch) -> None:
    _, session = await _session("member-stat")
    runtime = await runtime_of(session)
    answered = runtime._stat
    failure = SandboxError("the engine failed")

    async def failing(path: str) -> PathEntry | None:
        if path.endswith("/kept.txt"):
            raise failure
        return await answered(path)

    monkeypatch.setattr(runtime, "_stat", failing)
    with pytest.raises(SandboxError) as failed:
        await session.put_file(".", tar_of(("file", "kept.txt", b"x")), directory=True)
    assert failed.value is failure


async def test_a_directory_put_is_finished_with_the_last_member_at_each_landing_once_it_is_unpacked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, session = await _session("member-landed")
    runtime = await runtime_of(session)
    calls: list[tuple[str, str, dict[str, str]]] = []

    async def unpack(path: str, tar_stream: bytes, *, existing_directory: str) -> None:
        calls.append(("unpacked", path, {}))

    async def finish(path: str, landed: Mapping[str, tarfile.TarInfo]) -> None:
        calls.append(("finished", path, {landing: member.name for landing, member in landed.items()}))

    monkeypatch.setattr(runtime, "_put_directory", unpack)
    monkeypatch.setattr(runtime, "_finish_directory_put", finish)
    stream = tar_of(
        ("sym", "l", "sub"), ("file", "l/f", b"1"), ("file", "sub/f", b"2"), ("file", "l/g", b"3"), ("sym", "l", ".")
    )
    await session.put_file(".", stream, directory=True)
    root = runtime.workspace_path
    assert calls == [
        ("unpacked", root, {}),
        ("finished", root, {f"{root}/l": "l", f"{root}/sub/f": "sub/f", f"{root}/sub/g": "l/g"}),
    ]


def _a_member_of_every_kind() -> bytes:
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as archive:
        for name, kind, mode, linkname in (
            (".", tarfile.DIRTYPE, 0o700, ""),
            ("./d", tarfile.DIRTYPE, 0o750, ""),
            ("./fifo", tarfile.FIFOTYPE, 0o640, ""),
            ("./tool", tarfile.REGTYPE, 0o4755, ""),
            ("./venv", tarfile.SYMTYPE, 0o777, "/usr/bin/python3"),
        ):
            member = tarfile.TarInfo(name)
            member.type, member.mode, member.linkname = kind, mode, linkname
            member.size = 4 if kind == tarfile.REGTYPE else 0
            archive.addfile(member, io.BytesIO(b"tool"[: member.size]))
    return stream.getvalue()


async def test_a_directory_got_and_put_back_keeps_every_member_s_kind_mode_and_target() -> None:
    _, session = await _session("round-trip")
    given = _a_member_of_every_kind()
    await session.put_file("from", given, directory=True)
    got = await session.get_file("from", directory=True)
    await session.put_file("to", got, directory=True)

    def members(stream: bytes) -> list[tuple[str, bytes, int, str]]:
        with tarfile.open(fileobj=io.BytesIO(stream), mode="r:") as archive:
            return [(member.name, member.type, member.mode, member.linkname) for member in archive.getmembers()]

    assert members(got) == members(given)
    assert await session.get_file("to", directory=True) == got
    assert [(entry.name, entry.kind) for entry in await session.list_dir("to")] == [
        ("d", "dir"),
        ("fifo", "file"),
        ("tool", "file"),
        ("venv", "file"),
    ]


async def test_a_runtime_s_directory_get_that_is_no_tar_is_the_base_error(monkeypatch: pytest.MonkeyPatch) -> None:
    _, session = await _session("get-no-tar")
    await session.put_file("sub/inner.txt", b"inner")

    async def no_tar(path: str) -> bytes:
        return b"no tar stream"

    monkeypatch.setattr(await runtime_of(session), "_get_directory", no_tar)
    with pytest.raises(SandboxError, match=r"^the directory transfer is not a tar stream: ") as failed:
        await session.get_file("sub", directory=True)
    assert type(failed.value) is SandboxError


async def test_the_marker_is_in_no_listing_and_no_directory_get_of_the_root() -> None:
    _, session = await _session("marker-hidden")
    await _plant_marker(session)
    await session.put_file("seen.txt", b"seen")
    await session.put_file("sub/inner.txt", b"inner")

    assert {entry.name for entry in await session.list_dir(".")} == {"seen.txt", "sub"}
    with tarfile.open(fileobj=io.BytesIO(await session.get_file(".", directory=True))) as archive:
        assert archive.getnames() == [".", "./seen.txt", "./sub", "./sub/inner.txt"]
    with tarfile.open(fileobj=io.BytesIO(await session.get_file("sub", directory=True))) as archive:
        assert archive.getnames() == [".", "./inner.txt"]


async def test_through_a_link_to_the_root_the_marker_is_in_no_listing_no_directory_get_and_no_directory_put() -> None:
    _, session = await _session("marker-link")
    await _plant_marker(session)
    await session.put_file("seen.txt", b"seen")
    await session.exec(["ln", "-s", ".", "rootlink"], timeout_seconds=5)

    assert {entry.name for entry in await session.list_dir("rootlink")} == {"rootlink", "seen.txt"}
    with tarfile.open(fileobj=io.BytesIO(await session.get_file("rootlink", directory=True))) as archive:
        assert archive.getnames() == [".", "./rootlink", "./seen.txt"]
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
        with pytest.raises(SandboxNotADirectoryError, match=r"^path 'afile' is not a directory$"):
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
    monkeypatch.setattr(kit_session, "directory_put_members", scanned.append)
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
    runtime = await runtime_of(session)
    asked: list[str] = []
    answered = runtime._stat

    async def counted(at: str) -> PathEntry | None:
        asked.append(at)
        return await answered(at)

    monkeypatch.setattr(runtime, "_stat", counted)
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
    runtime = await runtime_of(session)
    pipe = f"{session.workspace_path}/pipe"
    answered = runtime._stat

    async def a_pipe(path: str) -> PathEntry | None:
        return PathEntry("other", None) if path == pipe else await answered(path)

    monkeypatch.setattr(runtime, "_stat", a_pipe)
    for call in (session.get_file("pipe"), session.put_file("pipe", b"x")):
        with pytest.raises(SandboxRefusedError, match=r"^path 'pipe' is not a regular file$"):
            await call


async def test_a_relative_cwd_resolves_through_its_links_and_an_absolute_one_runs_as_given(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, session = await _session("cwd")
    runtime = await runtime_of(session)
    start = runtime._exec_start
    started: list[str] = []

    async def recorded(argv: Sequence[str], *, cwd: str, timeout_seconds: float | None) -> SandboxExecHandle:
        started.append(cwd)
        return await start(argv, cwd=cwd, timeout_seconds=timeout_seconds)

    monkeypatch.setattr(runtime, "_exec_start", recorded)
    await session.put_file("real/inner.txt", b"x")
    await session.exec(["ln", "-s", "real", "reallink"], timeout_seconds=5)
    for cwd, expected in (
        (None, session.workspace_path),
        ("reallink", f"{session.workspace_path}/real"),
        ("/elsewhere", "/elsewhere"),
    ):
        result = await session.exec(["pwd"], cwd=cwd, timeout_seconds=5)
        assert result.stdout == f"{expected}\n"
        started.clear()
        await (await session.exec_start(["pwd"], cwd=cwd, timeout_seconds=5)).kill()
        assert started == [expected]


async def test_a_relative_cwd_through_a_link_out_of_the_workspace_is_refused_on_either_exec() -> None:
    _, session = await _session("cwd-out")
    await session.exec(["ln", "-s", "/", "outside"], timeout_seconds=5)
    calls: list[Callable[[], Awaitable[object]]] = [
        lambda: session.exec(["pwd"], cwd="outside/etc", timeout_seconds=5),
        lambda: session.exec_start(["pwd"], cwd="outside/etc", timeout_seconds=5),
    ]
    for call in calls:
        with pytest.raises(SandboxPathOutsideWorkspaceError, match=r"^path outside/etc leaves the workspace$"):
            await call()


_COMMANDS_IN_A_FOLDER: dict[str, Callable[[SandboxSession], Awaitable[object]]] = {
    "exec": lambda handle: handle.exec(["pwd"], cwd="sub", timeout_seconds=5),
    "exec_start": lambda handle: handle.exec_start(["pwd"], cwd="sub", timeout_seconds=5),
}


@in_virtual_time
@pytest.mark.parametrize("command", list(_COMMANDS_IN_A_FOLDER.values()), ids=list(_COMMANDS_IN_A_FOLDER))
async def test_a_command_whose_folder_s_lookup_does_not_answer_times_out_at_its_time_limit(
    monkeypatch: pytest.MonkeyPatch, command: Callable[[SandboxSession], Awaitable[object]]
) -> None:
    _, session = await _session("cwd-silent")

    async def silent(path: str) -> PathEntry | None:
        await asyncio.sleep(3600)
        return None

    monkeypatch.setattr(await runtime_of(session), "_stat", silent)
    loop = asyncio.get_running_loop()
    started = loop.time()
    with pytest.raises(SandboxExecTimeoutError) as timed_out:
        await command(session)
    assert timed_out.value.timeout_seconds == 5
    assert loop.time() - started == pytest.approx(5, abs=0.1)


@in_virtual_time
async def test_the_time_a_folder_s_lookup_took_comes_off_the_command_s_and_its_timeout_names_the_whole(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, session = await _session("cwd-slow")
    await session.put_file("sub/inner.txt", b"x")
    runtime = await runtime_of(session)
    answered = runtime._stat
    given: list[float] = []

    async def slow(path: str) -> PathEntry | None:
        await asyncio.sleep(2)
        return await answered(path)

    async def timing_out(argv: Sequence[str], **asked: Any) -> ExecResult:
        given.append(asked["timeout_seconds"])
        raise SandboxExecTimeoutError(timeout_seconds=asked["timeout_seconds"], stdout_len=1, stderr_len=0)

    monkeypatch.setattr(runtime, "_stat", slow)
    loop = asyncio.get_running_loop()
    started = loop.time()
    handle = await session.exec_start(["cat"], cwd="sub", timeout_seconds=5)
    with pytest.raises(SandboxExecTimeoutError) as interactive:
        await drain(handle.output)
    assert interactive.value.timeout_seconds == 5
    assert loop.time() - started == pytest.approx(5, abs=0.1)

    monkeypatch.setattr(runtime, "_exec", timing_out)
    with pytest.raises(SandboxExecTimeoutError) as one_shot:
        await session.exec(["true"], cwd="sub", timeout_seconds=5)
    assert (one_shot.value.timeout_seconds, one_shot.value.stdout_len) == (5, 1)
    assert given == [pytest.approx(3, abs=0.1)]


async def test_an_exec_with_no_deadline_reaches_the_runtime_so_and_its_output_is_under_no_bound() -> None:
    sandbox, session = await _session("no-deadline")
    with overridden_settings(sandbox, exec_output_max_bytes=4):
        handle = await session.exec_start(["cat"], timeout_seconds=None)
        await handle.write_stdin(b"past the bound")
        await handle.close_stdin()
        assert await drain(handle.output) == [
            SandboxStreamChunk(stream="stdout", data=b"past the bound"),
            SandboxStreamExit(exit_code=0),
        ]


_RUNTIME_ACTS: dict[str, Callable[[SandboxSession], Awaitable[object]]] = {
    "exec": lambda handle: handle.exec(["true"], timeout_seconds=5),
    "exec_start": lambda handle: handle.exec_start(["cat"], timeout_seconds=5),
    "put_file": lambda handle: handle.put_file("x", b"x"),
    "get_file": lambda handle: handle.get_file("x"),
    "list_dir": lambda handle: handle.list_dir("."),
}


async def test_every_runtime_act_runs_on_a_worker_that_did_not_create_the_session() -> None:
    sandbox, session = await _session("another-worker")
    await session.put_file("x", b"x")
    theirs = await with_permissive_policy(sandbox.peer()).get_session(session.id)
    for act in _RUNTIME_ACTS.values():
        await act(theirs)


@pytest.mark.parametrize("act", list(_RUNTIME_ACTS.values()), ids=list(_RUNTIME_ACTS))
async def test_a_runtime_act_on_an_asleep_session_is_refused(
    act: Callable[[SandboxSession], Awaitable[object]],
) -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    session = await sandbox.create_session(persistent_spec())
    await put_asleep(sandbox, session.id)
    with pytest.raises(SandboxSessionNotRunningError) as refused:
        await act(session)
    assert (refused.value.session_id, refused.value.state) == (session.id, "asleep")


async def test_a_runtime_act_on_a_session_that_is_gone_is_refused_as_not_found() -> None:
    sandbox, session = await _session("gone")
    row = await sandbox.read_session(session.id)
    await sandbox.session_ledger.remove_ended(row, disks_removed=True)
    with pytest.raises(SandboxSessionNotFoundError, match=session.id):
        await session.exec(["true"], timeout_seconds=5)


async def test_a_running_row_whose_compute_cannot_be_reached_gives_its_handle_and_fails_its_acts() -> None:
    sandbox, session = await _session("unreachable")
    with wrapped_primitive(sandbox, "_session", raising(OSError("no such compute"))):
        handle = await sandbox.get_session(session.id)
        assert handle.id == session.id
        with pytest.raises(
            SandboxError,
            match=f"^the compute the row {session.id} records could not be reached: no such compute$",
        ) as failed:
            await handle.exec(["true"], timeout_seconds=5)
        assert type(failed.value) is SandboxError


async def test_a_running_row_that_records_no_compute_is_read_with_the_reason_and_fails_its_acts() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    claim = Claim.new(60)
    row = a_creating_row("no-ref")
    await sandbox.session_ledger.take_for_create(row, claim)
    await sandbox.session_ledger.write_running(
        replace(row, state="running"), claim, updated_at=sandbox.session_ledger.stamp()
    )
    handle = await sandbox.get_session(row.id)
    unread = SandboxResourceReading(reason=f"the running row {row.id} records no compute")
    info = await handle.info()
    assert (info.state, info.cpu, info.memory) == ("running", unread, unread)
    with pytest.raises(SandboxError, match=f"^the running row {row.id} records no compute$"):
        await handle.exec(["true"], timeout_seconds=5)


async def test_the_session_carries_the_policy_it_runs_under() -> None:
    sandbox, session = await _session("policy")
    assert session.policy == permissive_policy()
    assert (await with_permissive_policy(sandbox.peer()).get_session(session.id)).policy == permissive_policy()


@pytest.mark.parametrize("body", [b"not a tar stream", b""], ids=["garbage", "empty"])
async def test_a_directory_put_that_is_no_tar_stream_is_refused_before_the_runtime_runs(
    monkeypatch: pytest.MonkeyPatch, body: bytes
) -> None:
    _, session = await _session("not-a-tar")
    unpacked: list[str] = []

    async def _unpack_anything(path: str, tar_stream: bytes, *, existing_directory: str) -> None:
        unpacked.append(path)

    monkeypatch.setattr((await runtime_of(session)), "_put_directory", _unpack_anything)
    with pytest.raises(SandboxNotATarStreamError, match=r"^the directory transfer is not a tar stream: ") as refused:
        await session.put_file("dir", body, directory=True)
    assert isinstance(refused.value.__cause__, tarfile.TarError)
    assert unpacked == []


@in_virtual_time
async def test_a_file_transfer_past_its_timeout_fails_naming_the_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    sandbox, session = await _session("slow-transfer")
    await session.put_file("note.txt", b"note")
    runtime = await runtime_of(session)

    async def slow_get_file(path: str) -> bytes:
        await asyncio.sleep(5)
        return b""

    monkeypatch.setattr(runtime, "_get_file", slow_get_file)
    with (
        overridden_settings(sandbox, file_transfer_timeout_seconds=0.05),
        pytest.raises(SandboxError, match=r"^the transfer of note\.txt exceeded its 0\.05s timeout$"),
    ):
        await session.get_file("note.txt")


@in_virtual_time
@pytest.mark.parametrize(
    ("verb", "act"),
    [("put_file", "the transfer of x"), ("get_file", "the transfer of x"), ("list_dir", r"the listing of \.")],
)
async def test_a_file_verb_whose_compute_does_not_answer_fails_at_the_transfer_timeout(verb: str, act: str) -> None:
    sandbox, session = await _session("slow-compute")
    with (
        wrapped_primitive(sandbox, "_session", delayed(5)),
        overridden_settings(sandbox, file_transfer_timeout_seconds=0.05),
        pytest.raises(SandboxError, match=rf"^{act} exceeded its 0\.05s timeout$"),
    ):
        await _RUNTIME_ACTS[verb](session)


async def test_another_worker_s_handle_reads_the_row_s_durability_and_workspace_path() -> None:
    sandbox, session = await _session("reader-row")
    reader = await with_permissive_policy(sandbox.peer()).get_session(session.id)

    assert (reader.durability, reader.workspace_path) == ("ephemeral", session.workspace_path)


@in_virtual_time
async def test_a_handle_on_a_creating_row_has_no_workspace_path() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    with wrapped_primitive(sandbox, "_create_compute", delayed(0.5)):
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
        await create
