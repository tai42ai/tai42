"""A session's directories through the engine's archive API, its listing by the kit's command, and an exec's env."""

from __future__ import annotations

import io
import tarfile
import time
from datetime import UTC, datetime

import pytest
from tai42_contract.sandbox import (
    SandboxDirEntry,
    SandboxError,
    SandboxFileNotFoundError,
    SandboxNotADirectoryError,
)
from tai42_kit.sandbox.conformance_harness import tar_of
from tai42_kit.sandbox.dir_listing import list_dir_command

from tai42_sandbox_docker.exec_control import wrap_command
from tai42_sandbox_docker.sessions import WORKSPACE_PATH

from .conftest import FakeContainer, FakeDocker, bare_container, container_session, docker_sandbox, session_spec

_TREE = tar_of(
    ("dir", ".", None),
    ("file", "./a.txt", b"alpha"),
    ("dir", "./sub", None),
    ("file", "./sub/b.txt", b"beta"),
    ("sym", "./sub/to-a", "../a.txt"),
    ("fifo", "./pipe", None),
)


def _members(stream: bytes) -> list[tuple[str, str, bytes | str | None]]:
    """Each member of the tar ``stream`` as ``(kind, name, value)``, in its order."""
    members: list[tuple[str, str, bytes | str | None]] = []
    with tarfile.open(fileobj=io.BytesIO(stream)) as tar:
        for member in tar.getmembers():
            if member.isdir():
                members.append(("dir", member.name, None))
            elif member.issym():
                members.append(("sym", member.name, member.linkname))
            elif member.isfifo():
                members.append(("fifo", member.name, None))
            else:
                extracted = tar.extractfile(member)
                assert extracted is not None
                members.append(("file", member.name, extracted.read()))
    return sorted(members, key=lambda member: member[1])


async def test_a_file_put_and_the_directories_made_on_its_way_carry_the_time_of_the_put(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    container = bare_container()
    container.files["/workspace"] = None
    archives = _recorded_archives(monkeypatch, container)
    before = int(time.time())
    await container_session(container)._put_file("/workspace/a/b/c.txt", b"c", existing_directory="/workspace")
    after = time.time()
    times = _modified_times(archives[0])
    assert list(times) == ["a", "a/b", "a/b/c.txt"]
    assert all(before <= modified <= after for modified in times.values())


async def test_the_directories_made_for_a_directory_put_carry_its_time_and_its_own_entry_keeps_the_stream_s(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    container = bare_container()
    container.files["/workspace"] = None
    archives = _recorded_archives(monkeypatch, container)
    own = tarfile.TarInfo(".")
    own.type = tarfile.DIRTYPE
    own.mtime = 1700000000
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as tar:
        tar.addfile(own)
    session = container_session(container)
    before = int(time.time())
    await session._put_directory("/workspace/x/y", stream.getvalue(), existing_directory="/workspace")
    await session._put_directory("/workspace/z", tar_of(("file", "./c.txt", b"c")), existing_directory="/workspace")
    after = time.time()
    made = _modified_times(archives[0])
    assert before <= made["x"] <= after
    assert made["x/y"] == 1700000000
    assert before <= _modified_times(archives[2])["z"] <= after


def _modified_times(archive: bytes) -> dict[str, float]:
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        return {member.name: member.mtime for member in tar.getmembers()}


def _recorded_archives(monkeypatch: pytest.MonkeyPatch, container: FakeContainer) -> list[bytes]:
    archives: list[bytes] = []
    extract = container.extract

    async def recording(path: str, data: bytes, *, as_own_user: bool) -> None:
        archives.append(data)
        await extract(path, data, as_own_user=as_own_user)

    monkeypatch.setattr(container, "extract", recording)
    return archives


def _recorded_extracts(monkeypatch: pytest.MonkeyPatch, container: FakeContainer) -> list[tuple[str, list[str]]]:
    extracts: list[tuple[str, list[str]]] = []
    extract = container.extract

    async def recording(path: str, data: bytes, *, as_own_user: bool) -> None:
        with tarfile.open(fileobj=io.BytesIO(data)) as tar:
            extracts.append((path, tar.getnames()))
        await extract(path, data, as_own_user=as_own_user)

    monkeypatch.setattr(container, "extract", recording)
    return extracts


# -- the verbs through the kit ------------------------------------------------------


async def test_the_directory_verbs_and_the_listing_answer_through_the_kit(fake_docker: FakeDocker) -> None:
    fake_docker.seed_image("img:1")
    sandbox = docker_sandbox(fake_docker)
    session = await sandbox.create_session(session_spec(workspace_key="dirs", durability="persistent"))
    [container] = fake_docker.store_containers
    await session.put_file("tree", _TREE, directory=True)
    assert _members(await session.get_file("tree", directory=True)) == _members(_TREE)
    container.exec_frames = [(1, b"/workspace/tree/a.txt|81a4|5|1700000000\n")]
    assert [entry.name for entry in await session.list_dir("tree")] == ["a.txt"]


# -- the owner of what a put lays ----------------------------------------------------


def _tree_of_another_user() -> bytes:
    """A tar of a directory, the directory in it and that one's file, all owned by the user 501."""
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as tar:
        for name, kind in ((".", tarfile.DIRTYPE), ("./sub", tarfile.DIRTYPE), ("./sub/b.txt", tarfile.REGTYPE)):
            member = tarfile.TarInfo(name)
            member.type = kind
            member.uid = member.gid = 501
            tar.addfile(member)
    return stream.getvalue()


async def test_a_file_put_and_the_directories_made_on_its_way_belong_to_the_container_s_own_user(
    fake_docker: FakeDocker,
) -> None:
    fake_docker.seed_image("img:1", user="1000:1000")
    session = await docker_sandbox(fake_docker).create_session(session_spec())
    [container] = fake_docker.store_containers
    await session.put_file("notes/today/a.txt", b"a")
    assert container.owners == {
        "/workspace/notes": (1000, 1000),
        "/workspace/notes/today": (1000, 1000),
        "/workspace/notes/today/a.txt": (1000, 1000),
    }


async def test_a_directory_put_belongs_to_the_container_s_own_user_whatever_owners_its_stream_names(
    fake_docker: FakeDocker,
) -> None:
    fake_docker.seed_image("img:1", user="1000:1000")
    session = await docker_sandbox(fake_docker).create_session(session_spec())
    [container] = fake_docker.store_containers
    await session.put_file("made/tree", _tree_of_another_user(), directory=True)
    assert container.owners == {
        "/workspace/made": (1000, 1000),
        "/workspace/made/tree": (1000, 1000),
        "/workspace/made/tree/sub": (1000, 1000),
        "/workspace/made/tree/sub/b.txt": (1000, 1000),
    }


@pytest.mark.parametrize("reported", ["", None], ids=["an-empty-user", "no-user-field"])
async def test_a_directory_put_into_the_session_of_an_image_that_names_no_user_belongs_to_root(
    fake_docker: FakeDocker, reported: str | None
) -> None:
    fake_docker.seed_image("img:1", user=reported)
    session = await docker_sandbox(fake_docker).create_session(session_spec())
    [container] = fake_docker.store_containers
    await session.put_file("tree", _tree_of_another_user(), directory=True)
    assert container.owners == {
        "/workspace/tree": (0, 0),
        "/workspace/tree/sub": (0, 0),
        "/workspace/tree/sub/b.txt": (0, 0),
    }


# -- a directory put -----------------------------------------------------------------


async def test_a_directory_put_into_a_standing_directory_extracts_the_stream_there_as_it_is(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    container = bare_container()
    container.files["/workspace/dir"] = None
    extracts = _recorded_extracts(monkeypatch, container)
    session = container_session(container)
    await session._put_directory("/workspace/dir", _TREE, existing_directory="/workspace/dir")
    with tarfile.open(fileobj=io.BytesIO(_TREE)) as tar:
        assert extracts == [("/workspace/dir", tar.getnames())]
    assert container.files["/workspace/dir/sub/b.txt"] == b"beta"
    assert container.links["/workspace/dir/sub/to-a"] == "../a.txt"
    assert "/workspace/dir/pipe" in container.fifos


async def test_a_directory_put_at_a_missing_path_makes_it_under_its_existing_directory_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    container = bare_container()
    container.files["/workspace/dir"] = None
    extracts = _recorded_extracts(monkeypatch, container)
    session = container_session(container)
    await session._put_directory(
        "/workspace/dir/x/y", tar_of(("file", "./c.txt", b"c")), existing_directory="/workspace/dir"
    )
    assert extracts == [("/workspace/dir", ["x", "x/y"]), ("/workspace/dir/x/y", ["./c.txt"])]
    assert container.files["/workspace/dir/x/y/c.txt"] == b"c"


async def test_a_directory_put_at_a_missing_path_makes_it_as_the_stream_s_own_entry_has_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    container = bare_container()
    container.files["/workspace/dir"] = None
    archives = _recorded_archives(monkeypatch, container)
    own = tarfile.TarInfo(".")
    own.type = tarfile.DIRTYPE
    own.mode = 0o700
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as tar:
        tar.addfile(own)
    await container_session(container)._put_directory(
        "/workspace/dir/x/y", stream.getvalue(), existing_directory="/workspace/dir"
    )
    with tarfile.open(fileobj=io.BytesIO(archives[0])) as tar:
        made = {member.name: member.mode for member in tar.getmembers()}
    assert made == {"x": 0o755, "x/y": 0o700}


async def test_a_directory_put_whose_existing_directory_became_a_file_raises_the_engine_s_error() -> None:
    container = bare_container()
    container.files["/workspace/dir"] = b"now a file"
    session = container_session(container)
    with pytest.raises(SandboxError, match=r"docker engine error \[400\]: extraction point is not a directory"):
        await session._put_directory(
            "/workspace/dir/x", tar_of(("file", "./c.txt", b"c")), existing_directory="/workspace/dir"
        )
    assert "/workspace/dir/x/c.txt" not in container.files


async def test_a_directory_put_the_engine_refuses_raises_the_engine_s_error() -> None:
    container = bare_container()
    session = container_session(container)
    container.files["/workspace/dir"] = b"a file"
    with pytest.raises(SandboxError, match=r"docker engine error \[400\]: extraction point is not a directory"):
        await session._put_archive("/workspace/dir", _TREE)


# -- a directory get -----------------------------------------------------------------


async def test_a_directory_get_asks_the_engine_for_the_directory_s_dot_and_returns_its_entries_named_from_inside() -> (
    None
):
    container = bare_container()
    container.files["/workspace/dir"] = None
    session = container_session(container)
    await session._put_directory("/workspace/dir", _TREE, existing_directory="/workspace/dir")
    container.docker.requested.clear()
    stream = await session._get_directory("/workspace/dir")
    assert container.docker.requested == ["/workspace/dir/."]
    assert _members(stream) == _members(_TREE)


async def test_a_directory_got_and_put_back_elsewhere_is_as_it_was() -> None:
    container = bare_container()
    container.files["/workspace/src"] = None
    session = container_session(container)
    await session._put_directory("/workspace/src", _TREE, existing_directory="/workspace/src")
    await session._put_directory(
        "/workspace/copy", await session._get_directory("/workspace/src"), existing_directory=WORKSPACE_PATH
    )
    assert _members(await session._get_directory("/workspace/copy")) == _members(_TREE)


async def test_the_workspace_root_is_got_as_its_dot() -> None:
    container = bare_container()
    session = container_session(container)
    await session._put_file("/workspace/top.txt", b"top", existing_directory=WORKSPACE_PATH)
    stream = await session._get_directory(WORKSPACE_PATH)
    assert container.docker.requested == ["/workspace/."]
    assert _members(stream) == [("dir", ".", None), ("file", "./top.txt", b"top")]


async def test_a_directory_gone_since_the_kit_read_it_is_a_miss() -> None:
    container = bare_container()
    session = container_session(container)
    with pytest.raises(SandboxFileNotFoundError):
        await session._get_directory("/workspace/gone")


async def test_a_file_where_the_kit_read_a_directory_is_refused_as_no_directory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    container = bare_container()
    container.files["/workspace/dir"] = None
    container.files["/workspace/dir/inner"] = b"x"
    session = container_session(container)

    stat_of_a_file = container.archive_response("/workspace/dir/inner")
    monkeypatch.setattr(container, "archive_response", lambda path: stat_of_a_file)
    with pytest.raises(SandboxNotADirectoryError):
        await session._get_directory("/workspace/dir")
    assert stat_of_a_file.closed


async def test_a_directory_get_the_engine_fails_raises_the_engine_s_error() -> None:
    container = bare_container()
    container.get_archive_error = 500
    session = container_session(container)
    with pytest.raises(SandboxError, match=r"docker engine error \[500\]"):
        await session._get_directory("/workspace/dir")


# -- the listing ---------------------------------------------------------------------


async def test_a_listing_runs_the_kit_s_command_in_the_container_and_reads_its_output() -> None:
    container = bare_container()
    container.exec_frames = [(1, b"/workspace/dir/a.txt|81a4|5|1700000000\n/workspace/dir/sub|41ed|4096|1700000001\n")]
    session = container_session(container)
    entries = await session._list_dir("/workspace/dir")
    [exec_obj] = container.execs
    assert exec_obj.cmd == wrap_command(exec_obj.cmd[3], list_dir_command("/workspace/dir"))
    assert entries == [
        SandboxDirEntry(name="a.txt", kind="file", bytes=5, modified_at=datetime.fromtimestamp(1700000000, tz=UTC)),
        SandboxDirEntry(name="sub", kind="dir", bytes=4096, modified_at=datetime.fromtimestamp(1700000001, tz=UTC)),
    ]


async def test_a_listing_whose_command_fails_raises_its_stderr() -> None:
    container = bare_container()
    container.exec_frames = [(2, b"find: '/workspace/dir': Permission denied\n")]
    container.exec_exit_code = 1
    session = container_session(container)
    with pytest.raises(SandboxError, match="Permission denied"):
        await session._list_dir("/workspace/dir")


# -- an exec's environment -----------------------------------------------------------


async def test_an_exec_is_created_with_no_environment_of_its_own_whatever_its_stdin_carries() -> None:
    container = bare_container()
    session = container_session(container)
    await session._exec(
        ["env"], cwd=WORKSPACE_PATH, stdin=b"TOKEN=s3cr3t\0", timeout_seconds=5, max_output_bytes=1 << 20
    )
    await session._exec_start(["cat"], cwd=WORKSPACE_PATH, timeout_seconds=5)
    assert [sorted(options) for options in container.exec_options] == [
        ["stderr", "stdin", "stdout", "tty", "workdir"],
        ["stderr", "stdin", "stdout", "tty", "workdir"],
    ]
    assert all("s3cr3t" not in repr(options) for options in container.exec_options)
