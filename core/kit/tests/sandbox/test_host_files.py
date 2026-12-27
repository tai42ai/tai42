"""A host provider's answer of what is at a path, its transfer of a regular file, anything else refused, and of a
directory, every entry as it is."""

from __future__ import annotations

import asyncio
import errno
import io
import json
import os
import shutil
import stat
import tarfile
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from tai42_contract.sandbox import (
    SandboxError,
    SandboxFileNotFoundError,
    SandboxIsADirectoryError,
)

from tai42_kit.sandbox import host_files
from tai42_kit.sandbox.host_files import (
    list_host_directory,
    pack_host_directory,
    read_host_file,
    stat_host_path,
    unpack_into_host_directory,
    write_host_file,
)
from tai42_kit.sandbox.session import PathEntry
from tai42_kit.time_testing import WAIT_TIMEOUT_S


@pytest.fixture
def root(tmp_path: Path) -> str:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    return os.path.realpath(workspace)


def _no_reader_on(fifo: str) -> bool:
    """Whether no process holds ``fifo`` open for reading: a non-blocking writer's open then fails ``ENXIO``."""
    try:
        os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))
    except OSError as exc:
        if exc.errno == errno.ENXIO:
            return True
        raise
    return False


def _no_writer_on(fifo: str) -> bool:
    """Whether no process holds ``fifo`` open for writing: a non-blocking reader then reads its end at once."""
    fd = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
    try:
        return os.read(fd, 1) == b""
    except BlockingIOError:
        return False
    finally:
        os.close(fd)


async def test_a_regular_file_round_trips_its_missing_directories_made(root: str) -> None:
    await write_host_file(os.path.join(root, "sub/dir/note.txt"), b"bytes")
    assert await read_host_file(os.path.join(root, "sub/dir/note.txt")) == b"bytes"


async def test_a_write_over_a_longer_file_leaves_the_new_bytes_alone(root: str) -> None:
    await write_host_file(os.path.join(root, "note.txt"), b"a longer first content")
    await write_host_file(os.path.join(root, "note.txt"), b"short")
    assert Path(root, "note.txt").read_bytes() == b"short"


@pytest.mark.parametrize("path", ["absent.txt", "afile/inner.txt"])
async def test_a_read_of_a_path_that_names_nothing_is_a_miss_naming_the_path(root: str, path: str) -> None:
    Path(root, "afile").write_bytes(b"x")
    with pytest.raises(SandboxFileNotFoundError) as missed:
        await read_host_file(os.path.join(root, path))
    assert missed.value.path == os.path.join(root, path)


async def test_a_read_of_a_directory_is_refused_by_its_class(root: str) -> None:
    Path(root, "adir").mkdir()
    with pytest.raises(SandboxIsADirectoryError) as refused:
        await read_host_file(os.path.join(root, "adir"))
    assert refused.value.path == os.path.join(root, "adir")


async def test_a_read_the_host_refuses_otherwise_is_the_base_error_naming_the_path(root: str) -> None:
    path = "n" * 300
    with pytest.raises(SandboxError, match=rf"^sandbox get_file failed for '{os.path.join(root, path)}': ") as failed:
        await read_host_file(os.path.join(root, path))
    assert type(failed.value) is SandboxError
    assert isinstance(failed.value.__cause__, OSError)
    assert failed.value.__cause__.errno == errno.ENAMETOOLONG


async def test_a_write_at_a_directory_is_the_base_error(root: str) -> None:
    Path(root, "adir").mkdir()
    with pytest.raises(SandboxError, match=rf"^sandbox put_file failed for '{os.path.join(root, 'adir')}': ") as failed:
        await write_host_file(os.path.join(root, "adir"), b"x")
    assert type(failed.value) is SandboxError


def _content_of(path: str) -> bytes | None:
    return Path(path).read_bytes() if os.path.exists(path) else None


# How long the write body of a cancelled write is held past its caller's timeout.
_SLOW_WRITE_SECONDS = 0.3


@pytest.mark.parametrize("before", [b"before", None], ids=["over-a-file", "where-nothing-was"])
async def test_a_write_whose_caller_timed_out_leaves_its_file_as_it_was_then_and_later(
    root: str, monkeypatch: pytest.MonkeyPatch, before: bytes | None
) -> None:
    path = os.path.join(root, "note.txt")
    if before is not None:
        Path(path).write_bytes(before)
    body = host_files._write_regular_file
    ended = threading.Event()

    def _slow_body(*args: object) -> None:
        time.sleep(_SLOW_WRITE_SECONDS)
        try:
            body(*args)  # type: ignore[arg-type]
        finally:
            ended.set()

    monkeypatch.setattr(host_files, "_write_regular_file", _slow_body)
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(_SLOW_WRITE_SECONDS / 6):
            await write_host_file(path, b"late")
    assert _content_of(path) == before
    assert await asyncio.to_thread(ended.wait, WAIT_TIMEOUT_S)
    assert _content_of(path) == before
    assert os.listdir(root) == ([] if before is None else ["note.txt"])


async def test_a_write_over_a_file_keeps_its_permission_bits(root: str) -> None:
    path = os.path.join(root, "run.sh")
    Path(path).write_bytes(b"old")
    os.chmod(path, 0o700)
    await write_host_file(path, b"new")
    assert (Path(path).read_bytes(), os.stat(path).st_mode & 0o7777) == (b"new", 0o700)


async def test_a_write_whose_landing_fails_leaves_the_file_and_nothing_beside_it(
    root: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = os.path.join(root, "note.txt")
    Path(path).write_bytes(b"before")

    def _refused(_source: str, _target: str, **_directories: int) -> None:
        raise PermissionError(errno.EACCES, "refused")

    monkeypatch.setattr(os, "replace", _refused)
    with pytest.raises(SandboxError, match=rf"^sandbox put_file failed for '{path}': ") as failed:
        await write_host_file(path, b"new")
    assert isinstance(failed.value.__cause__, PermissionError)
    assert (os.listdir(root), Path(path).read_bytes()) == (["note.txt"], b"before")


@pytest.mark.parametrize("before", [b"before", None], ids=["over-a-file", "where-nothing-was"])
async def test_a_write_to_a_name_as_long_as_the_host_allows_lands(root: str, before: bytes | None) -> None:
    path = os.path.join(root, "n" * os.pathconf(root, "PC_NAME_MAX"))
    if before is not None:
        Path(path).write_bytes(before)
    await write_host_file(path, b"new")
    assert (Path(path).read_bytes(), os.listdir(root)) == (b"new", [os.path.basename(path)])


async def test_a_write_whose_directory_takes_no_new_entry_is_refused_naming_its_path_and_leaves_the_file(
    root: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = Path(root, "closed")
    directory.mkdir()
    path = str(directory / "note.txt")
    Path(path).write_bytes(b"before")
    open_path = os.open
    refused: list[str] = []

    # The host's refusal of a new entry, given whatever user the test runs as: root writes past a mode of 0o555.
    def _no_new_entry(file: str, flags: int, *args: int, dir_fd: int | None = None) -> int:
        if flags & os.O_CREAT and dir_fd is not None and os.path.samestat(os.fstat(dir_fd), directory.stat()):
            refused.append(file)
            raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), file)
        return open_path(file, flags, *args, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", _no_new_entry)
    with pytest.raises(SandboxError, match=rf"^sandbox put_file failed for '{path}': Permission denied$") as failed:
        await write_host_file(path, b"new")
    assert type(failed.value) is SandboxError
    assert refused
    assert (Path(path).read_bytes(), os.listdir(directory)) == (b"before", ["note.txt"])


@pytest.fixture
def swapped(root: str) -> _Swapped:
    """A workspace whose directory ``dir`` was swapped for a link to a directory outside it."""
    return _Swapped(root)


class _Swapped:
    def __init__(self, root: str) -> None:
        self.root = Path(root)
        self.outside = self.root.parent / "outside"
        (self.outside / "sub").mkdir(parents=True)
        (self.outside / "note.txt").write_bytes(b"outside")
        (self.outside / "sub" / "inner.txt").write_bytes(b"outside")
        self.before = _held(self.outside)
        self.directory = self.root / "dir"
        self.directory.symlink_to(self.outside)


def _held(directory: Path) -> dict[str, tuple[int, float, bytes]]:
    """Each entry under ``directory``: its mode, its time and a file's bytes."""
    return {
        str(path.relative_to(directory)): (
            path.lstat().st_mode,
            path.lstat().st_mtime,
            path.read_bytes() if path.is_file() else b"",
        )
        for path in directory.rglob("*")
    }


async def test_a_read_through_a_directory_swapped_for_a_link_reads_nothing_outside(swapped: _Swapped) -> None:
    with pytest.raises(SandboxFileNotFoundError):
        await read_host_file(str(swapped.directory / "note.txt"))
    with pytest.raises(SandboxFileNotFoundError):
        await read_host_file(str(swapped.directory / "sub" / "inner.txt"))


async def test_a_read_of_a_file_swapped_for_a_link_is_the_base_error(swapped: _Swapped) -> None:
    (swapped.root / "note.txt").symlink_to(swapped.outside / "note.txt")
    with pytest.raises(SandboxError, match="sandbox get_file failed for") as refused:
        await read_host_file(str(swapped.root / "note.txt"))
    assert type(refused.value) is SandboxError


@pytest.mark.parametrize("path", ["dir/note.txt", "dir/new.txt", "dir/made/new.txt", "dir/sub/inner.txt"])
async def test_a_write_through_a_directory_swapped_for_a_link_writes_nothing_outside(
    swapped: _Swapped, path: str
) -> None:
    with pytest.raises(SandboxError, match="sandbox put_file failed for"):
        await write_host_file(str(swapped.root / path), b"written")
    assert _held(swapped.outside) == swapped.before


async def test_a_write_to_a_file_swapped_for_a_link_is_refused_and_its_target_stays(swapped: _Swapped) -> None:
    link = swapped.root / "note.txt"
    link.symlink_to(swapped.outside / "note.txt")
    with pytest.raises(SandboxError, match=rf"^sandbox path '{link}' is not a regular file$"):
        await write_host_file(str(link), b"written")
    assert _held(swapped.outside) == swapped.before


@pytest.mark.parametrize("path", ["dir", "dir/sub"])
def test_a_listing_through_a_directory_swapped_for_a_link_is_refused(swapped: _Swapped, path: str) -> None:
    with pytest.raises(SandboxError, match="sandbox list_dir failed for"):
        list_host_directory(str(swapped.root / path))


def test_a_stat_through_a_directory_swapped_for_a_link_is_refused(swapped: _Swapped) -> None:
    with pytest.raises(SandboxError, match="sandbox stat of"):
        stat_host_path(str(swapped.directory / "note.txt"))


@pytest.mark.parametrize("path", ["dir", "dir/sub"])
async def test_a_pack_through_a_directory_swapped_for_a_link_is_refused(swapped: _Swapped, path: str) -> None:
    with pytest.raises(SandboxError, match=r"sandbox get_file\(directory=True\) failed for"):
        await pack_host_directory(str(swapped.root / path))


async def test_a_pack_whose_inner_directory_is_swapped_for_a_link_as_it_runs_carries_nothing_outside(
    swapped: _Swapped, monkeypatch: pytest.MonkeyPatch
) -> None:
    packed = swapped.root / "packed"
    (packed / "inner").mkdir(parents=True)
    lstat = os.lstat

    def swapped_once_seen(path: str, **kwargs: int) -> os.stat_result:
        seen = lstat(path, **kwargs)
        if os.path.basename(path) == "inner" and stat.S_ISDIR(seen.st_mode):
            (packed / "inner").rmdir()
            (packed / "inner").symlink_to(swapped.outside)
        return seen

    monkeypatch.setattr(os, "lstat", swapped_once_seen)
    with pytest.raises(SandboxError, match=r"sandbox get_file\(directory=True\) failed for"):
        await pack_host_directory(str(packed))


def _tar_of(*members: tuple[str, bytes, bytes]) -> bytes:
    """A tar of ``(name, type, value)`` members of mode 0777: a file's bytes, a link's target."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for name, kind, value in members:
            member = tarfile.TarInfo(name)
            member.type, member.mode = kind, 0o777
            if kind == tarfile.REGTYPE:
                member.size = len(value)
            member.linkname = value.decode() if kind == tarfile.SYMTYPE else ""
            archive.addfile(member, io.BytesIO(value) if kind == tarfile.REGTYPE else None)
    return buffer.getvalue()


@pytest.mark.parametrize("path", ["dir", "dir/sub", "dir/made"])
async def test_an_unpack_in_a_directory_swapped_for_a_link_writes_nothing_outside(swapped: _Swapped, path: str) -> None:
    stream = _tar_of((".", tarfile.DIRTYPE, b""), ("note.txt", tarfile.REGTYPE, b"laid"))
    with pytest.raises(SandboxError, match=r"sandbox put_file\(directory=True\) failed for"):
        await _unpack_where_the_host_is_the_session(swapped.root, str(swapped.root / path), stream)
    assert _held(swapped.outside) == swapped.before


@pytest.mark.parametrize("kind", [tarfile.REGTYPE, tarfile.DIRTYPE, tarfile.SYMTYPE, tarfile.FIFOTYPE])
@pytest.mark.parametrize("name", ["inner/note.txt", "inner/new"], ids=["over-a-file", "where-nothing-is"])
async def test_an_unpack_whose_member_s_directory_is_swapped_for_a_link_once_judged_writes_nothing_outside(
    swapped: _Swapped, monkeypatch: pytest.MonkeyPatch, name: str, kind: bytes
) -> None:
    inner = swapped.root / "inner"
    inner.mkdir()
    judged = host_files.walk_member_landing

    async def swapped_once_judged(member: str, **asked: Any) -> tuple[str, str | None]:
        landing = await judged(member, **asked)
        inner.rmdir()
        inner.symlink_to(swapped.outside)
        return landing

    monkeypatch.setattr(host_files, "walk_member_landing", swapped_once_judged)
    with pytest.raises(SandboxError, match=r"sandbox put_file\(directory=True\) failed for"):
        await _unpack_where_the_host_is_the_session(swapped.root, str(swapped.root), _tar_of((name, kind, b"laid")))
    assert _held(swapped.outside) == swapped.before


async def test_a_directory_swapped_for_a_link_before_its_mode_is_set_leaves_the_link_s_target_as_it_was(
    swapped: _Swapped, monkeypatch: pytest.MonkeyPatch
) -> None:
    judged = host_files.walk_member_landing

    async def swapped_before_the_last(member: str, **asked: Any) -> tuple[str, str | None]:
        if member == "last":
            (swapped.root / "made").rmdir()
            (swapped.root / "made").symlink_to(swapped.outside)
        return await judged(member, **asked)

    monkeypatch.setattr(host_files, "walk_member_landing", swapped_before_the_last)
    stream = _tar_of(("made", tarfile.DIRTYPE, b""), ("last", tarfile.REGTYPE, b"laid"))
    outside_mode = swapped.outside.stat().st_mode
    with pytest.raises(SandboxError, match=r"sandbox put_file\(directory=True\) failed for"):
        await _unpack_where_the_host_is_the_session(swapped.root, str(swapped.root), stream)
    assert swapped.outside.stat().st_mode == outside_mode


async def test_an_unpack_whose_caller_timed_out_lands_nothing_more(root: str, monkeypatch: pytest.MonkeyPatch) -> None:
    judged = host_files.walk_member_landing
    unpack = host_files._DirectoryPut.unpack
    at_the_second, reported, ended = threading.Event(), threading.Event(), threading.Event()

    async def held_at_the_second(member: str, **asked: Any) -> tuple[str, str | None]:
        landing = await judged(member, **asked)
        if member == "second":
            at_the_second.set()
            await asyncio.to_thread(reported.wait, WAIT_TIMEOUT_S)
        return landing

    def noted(put: host_files._DirectoryPut, tar_stream: bytes) -> None:
        try:
            unpack(put, tar_stream)
        finally:
            ended.set()

    monkeypatch.setattr(host_files, "walk_member_landing", held_at_the_second)
    monkeypatch.setattr(host_files._DirectoryPut, "unpack", noted)
    stream = _tar_of(*((name, tarfile.REGTYPE, b"laid") for name in ("first", "second", "third")))
    putting = asyncio.ensure_future(_unpack_where_the_host_is_the_session(Path(root), f"{root}/put", stream))
    assert await asyncio.to_thread(at_the_second.wait, WAIT_TIMEOUT_S)
    putting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await putting
    # A removal of the workspace meanwhile stays one.
    shutil.rmtree(Path(root, "put"))
    reported.set()
    assert await asyncio.to_thread(ended.wait, WAIT_TIMEOUT_S)
    assert os.listdir(root) == []


def test_an_entry_is_answered_by_its_kind(root: str) -> None:
    Path(root, "adir").mkdir()
    Path(root, "afile").write_bytes(b"x")
    os.mkfifo(os.path.join(root, "pipe"))
    assert stat_host_path(os.path.join(root, "adir")) == PathEntry("directory", None)
    assert stat_host_path(os.path.join(root, "afile")) == PathEntry("file", None)
    assert stat_host_path(os.path.join(root, "pipe")) == PathEntry("other", None)


@pytest.mark.parametrize("target", ["afile", "../elsewhere", "/etc", "gone"])
def test_a_link_is_answered_with_its_own_target_not_followed(root: str, target: str) -> None:
    Path(root, "afile").write_bytes(b"x")
    os.symlink(target, os.path.join(root, "link"))
    assert stat_host_path(os.path.join(root, "link")) == PathEntry("symlink", target)


def test_a_path_where_nothing_is_is_answered_as_nothing(root: str) -> None:
    assert stat_host_path(os.path.join(root, "absent")) is None


def test_a_host_failure_that_is_no_missing_entry_raises_naming_the_path(root: str) -> None:
    Path(root, "afile").write_bytes(b"x")
    under_a_file = os.path.join(root, "afile", "inner")
    with pytest.raises(SandboxError, match=rf"^sandbox stat of '{under_a_file}' failed: ") as failed:
        stat_host_path(under_a_file)
    assert type(failed.value) is SandboxError
    assert isinstance(failed.value.__cause__, NotADirectoryError)


async def test_a_read_of_a_fifo_with_no_writer_is_refused_at_once_and_leaves_no_reader(root: str) -> None:
    fifo = os.path.join(root, "pipe")
    os.mkfifo(fifo)
    with pytest.raises(SandboxError, match=rf"^sandbox path '{fifo}' is not a regular file$"):
        await asyncio.wait_for(read_host_file(os.path.join(root, "pipe")), WAIT_TIMEOUT_S)
    assert _no_reader_on(fifo)


async def test_a_write_to_a_fifo_with_no_reader_is_refused_at_once_and_leaves_no_writer(root: str) -> None:
    fifo = os.path.join(root, "pipe")
    os.mkfifo(fifo)
    with pytest.raises(SandboxError, match=rf"^sandbox path '{fifo}' is not a regular file$"):
        await asyncio.wait_for(write_host_file(os.path.join(root, "pipe"), b"bytes"), WAIT_TIMEOUT_S)
    assert _no_writer_on(fifo)


async def test_a_fifo_with_a_peer_is_refused_on_either_verb_and_nothing_moves(root: str) -> None:
    fifo = os.path.join(root, "pipe")
    os.mkfifo(fifo)
    # Read and write at once: the FIFO has a reader and a writer for the transfers to find.
    peer = os.open(fifo, os.O_RDWR | os.O_NONBLOCK)
    try:
        with pytest.raises(SandboxError, match=rf"^sandbox path '{fifo}' is not a regular file$"):
            await asyncio.wait_for(read_host_file(os.path.join(root, "pipe")), WAIT_TIMEOUT_S)
        with pytest.raises(SandboxError, match=rf"^sandbox path '{fifo}' is not a regular file$"):
            await asyncio.wait_for(write_host_file(os.path.join(root, "pipe"), b"bytes"), WAIT_TIMEOUT_S)
        with pytest.raises(BlockingIOError):
            os.read(peer, 1)
    finally:
        os.close(peer)


async def _unpack_where_the_host_is_the_session(root: Path, path: str, stream: bytes) -> None:
    """Unpack ``stream`` in ``path`` for a session whose paths are the host's, its workspace ``root``."""
    await unpack_into_host_directory(path, stream, root=str(root), host_path=lambda same: same)


def _every_kind_a_put_takes(directory: Path) -> None:
    """A directory with a file of mode 0640, a subdirectory, a fifo and a link leaving it."""
    (directory / "sub").mkdir()
    (directory / "sub" / "file").write_bytes(b"bytes")
    (directory / "sub" / "file").chmod(0o640)
    os.mkfifo(directory / "pipe", 0o600)
    os.symlink("../elsewhere", directory / "out")


def _every_kind(directory: Path) -> None:
    """Every kind a put takes, and a hard link, which a get carries."""
    _every_kind_a_put_takes(directory)
    os.link(directory / "sub" / "file", directory / "hard")


def test_a_directory_is_listed_by_name_each_entry_as_it_is(tmp_path: Path) -> None:
    _every_kind(tmp_path)
    listed = {entry.name: (entry.kind, entry.bytes) for entry in list_host_directory(str(tmp_path))}
    assert list(listed) == ["hard", "out", "pipe", "sub"]
    assert listed == {"hard": ("file", 5), "out": ("file", 0), "pipe": ("file", 0), "sub": ("dir", 0)}


def test_an_entry_that_goes_while_its_directory_is_listed_is_left_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("a", "gone", "z"):
        (tmp_path / name).write_bytes(b"x")
    listed_as = host_files._listed

    def gone_before_its_read(*entry: Any) -> object:
        (tmp_path / "gone").unlink(missing_ok=True)
        return listed_as(*entry)

    monkeypatch.setattr(host_files, "_listed", gone_before_its_read)
    assert [entry.name for entry in list_host_directory(str(tmp_path))] == ["a", "z"]


def test_a_name_that_is_no_utf_8_is_listed_as_text_json_holds_among_the_others(tmp_path: Path) -> None:
    for name in (b"a", b"caf\xe9", b"z"):
        Path(os.fsdecode(os.fsencode(tmp_path) + b"/" + name)).write_bytes(b"x")
    listed = list_host_directory(str(tmp_path))
    assert [json.loads(entry.model_dump_json())["name"] for entry in listed] == ["a", "caf\ufffd", "z"]


def test_a_link_that_leads_nowhere_is_listed_as_the_link_it_is(tmp_path: Path) -> None:
    (tmp_path / "file").write_bytes(b"bytes")
    (tmp_path / "loop").symlink_to("loop")
    (tmp_path / "through-a-file").symlink_to("file/inner")
    listed = {entry.name: (entry.kind, entry.bytes) for entry in list_host_directory(str(tmp_path))}
    assert listed == {"file": ("file", 5), "loop": ("file", 0), "through-a-file": ("file", 0)}


def test_a_listing_of_a_path_that_names_nothing_is_a_miss_naming_it(tmp_path: Path) -> None:
    with pytest.raises(SandboxFileNotFoundError) as missed:
        list_host_directory(str(tmp_path / "gone"))
    assert missed.value.path == str(tmp_path / "gone")


def test_a_listing_of_a_file_is_the_base_error_naming_it(tmp_path: Path) -> None:
    (tmp_path / "file").write_text("")
    with pytest.raises(SandboxError, match=r"sandbox list_dir failed for .*file"):
        list_host_directory(str(tmp_path / "file"))


async def test_a_directory_packs_as_dot_and_its_entries_beneath_it(tmp_path: Path) -> None:
    _every_kind(tmp_path)
    with tarfile.open(fileobj=io.BytesIO(await pack_host_directory(str(tmp_path)))) as archive:
        members = {member.name: member for member in archive.getmembers()}
    assert sorted(members) == [".", "./hard", "./out", "./pipe", "./sub", "./sub/file"]
    assert members["./out"].issym()
    assert members["./out"].linkname == "../elsewhere"
    assert members["./pipe"].isfifo()
    assert {members["./hard"].islnk(), members["./sub/file"].islnk()} == {True, False}


async def test_every_entry_a_packed_directory_held_lands_back_as_it_was(tmp_path: Path) -> None:
    source, landing = tmp_path / "source", tmp_path / "landing" / "made"
    source.mkdir()
    _every_kind_a_put_takes(source)
    await _unpack_where_the_host_is_the_session(tmp_path, str(landing), await pack_host_directory(str(source)))
    assert (landing / "sub" / "file").read_bytes() == b"bytes"
    assert stat.S_IMODE((landing / "sub" / "file").stat().st_mode) == 0o640
    assert stat.S_ISFIFO((landing / "pipe").lstat().st_mode)
    assert os.readlink(landing / "out") == "../elsewhere"


async def test_a_packed_directory_put_back_over_itself_stands_as_it_was(tmp_path: Path) -> None:
    _every_kind_a_put_takes(tmp_path)
    await _unpack_where_the_host_is_the_session(tmp_path, str(tmp_path), await pack_host_directory(str(tmp_path)))
    assert (tmp_path / "sub" / "file").read_bytes() == b"bytes"
    assert stat.S_IMODE((tmp_path / "sub" / "file").stat().st_mode) == 0o640
    assert stat.S_ISFIFO((tmp_path / "pipe").lstat().st_mode)
    assert os.readlink(tmp_path / "out") == "../elsewhere"


def _lay(kind: str, at: Path, link_target: str) -> None:
    """A file, a link to ``link_target`` or a fifo at ``at``."""
    if kind == "file":
        at.write_bytes(b"laid")
    elif kind == "link":
        at.symlink_to(link_target)
    else:
        os.mkfifo(at, 0o640)


def _release_a_writer_blocked_on(path: Path) -> None:
    """Open and close a reader on ``path`` where it is a fifo, so a writer waiting for one goes on."""
    if stat.S_ISFIFO(path.lstat().st_mode):
        os.close(os.open(path, os.O_RDONLY | os.O_NONBLOCK))


@pytest.mark.parametrize("standing", ["file", "link", "fifo"])
@pytest.mark.parametrize("member", ["file", "link", "fifo"])
async def test_a_member_that_is_no_directory_takes_the_place_of_what_stands_at_its_name(
    tmp_path: Path, member: str, standing: str
) -> None:
    source, landing, outside = tmp_path / "source", tmp_path / "landing", tmp_path / "outside"
    source.mkdir()
    landing.mkdir()
    outside.write_bytes(b"outside")
    _lay(member, source / "entry", "laid-target")
    _lay(standing, landing / "entry", str(outside))
    stream = await pack_host_directory(str(source))
    try:
        await asyncio.wait_for(_unpack_where_the_host_is_the_session(tmp_path, str(landing), stream), WAIT_TIMEOUT_S)
    finally:
        _release_a_writer_blocked_on(landing / "entry")
    laid = (landing / "entry").lstat().st_mode
    if member == "file":
        assert stat.S_ISREG(laid)
        assert (landing / "entry").read_bytes() == b"laid"
    elif member == "link":
        assert os.readlink(landing / "entry") == "laid-target"
    else:
        assert stat.S_ISFIFO(laid)
    assert outside.read_bytes() == b"outside"


async def test_a_member_through_a_link_lands_where_the_session_reads_the_link(tmp_path: Path) -> None:
    session_root, disk = tmp_path / "session-root", tmp_path / "disk"
    (session_root / "inner").mkdir(parents=True)
    (session_root / "inner" / "file").write_bytes(b"host")
    (disk / "inner").mkdir(parents=True)
    (disk / "sub").symlink_to(session_root / "inner")
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        directory = tarfile.TarInfo("./sub/made")
        directory.type, directory.mode = tarfile.DIRTYPE, 0o750
        archive.addfile(directory)
        member = tarfile.TarInfo("./sub/made/file")
        member.size = len(b"bytes")
        archive.addfile(member, io.BytesIO(b"bytes"))
        member = tarfile.TarInfo("./sub/file")
        member.size = len(b"bytes")
        archive.addfile(member, io.BytesIO(b"bytes"))

    def host_path(path: str) -> str:
        return str(disk / os.path.relpath(path, session_root))

    await unpack_into_host_directory(str(session_root), buffer.getvalue(), root=str(session_root), host_path=host_path)
    assert (disk / "inner" / "file").read_bytes() == b"bytes"
    assert (disk / "inner" / "made" / "file").read_bytes() == b"bytes"
    assert stat.S_IMODE((disk / "inner" / "made").stat().st_mode) == 0o750
    assert os.readlink(disk / "sub") == str(session_root / "inner")
    assert (session_root / "inner" / "file").read_bytes() == b"host"
    assert sorted(os.listdir(session_root / "inner")) == ["file"]


def _a_directory_through_a_link_then_the_link_moved(workspace: Path, new_target: str) -> bytes:
    """``workspace`` holding ``d1/``, ``d2/d`` of mode 0755 and ``l -> d1``; a tar laying ``./l/d``, then ``./l``."""
    (workspace / "d1").mkdir(parents=True)
    (workspace / "d2" / "d").mkdir(parents=True)
    (workspace / "d2" / "d").chmod(0o755)
    (workspace / "l").symlink_to("d1")
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        directory = tarfile.TarInfo("./l/d")
        directory.type, directory.mode, directory.mtime = tarfile.DIRTYPE, 0o700, 0
        archive.addfile(directory)
        link = tarfile.TarInfo("./l")
        link.type, link.linkname = tarfile.SYMTYPE, new_target
        archive.addfile(link)
    return buffer.getvalue()


async def test_a_directory_keeps_its_mode_and_time_where_it_was_laid_when_a_later_member_moves_the_link_it_went_through(
    tmp_path: Path,
) -> None:
    stream = _a_directory_through_a_link_then_the_link_moved(tmp_path, "d2")
    standing = (tmp_path / "d2" / "d").stat()
    await _unpack_where_the_host_is_the_session(tmp_path, str(tmp_path), stream)
    laid = (tmp_path / "d1" / "d").stat()
    assert (stat.S_IMODE(laid.st_mode), laid.st_mtime) == (0o700, 0)
    after = (tmp_path / "d2" / "d").stat()
    assert (stat.S_IMODE(after.st_mode), after.st_mtime_ns) == (0o755, standing.st_mtime_ns)
    assert os.readlink(tmp_path / "l") == "d2"


async def test_a_directory_laid_through_a_link_a_later_member_points_out_of_the_workspace_lands_and_the_put_holds(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    stream = _a_directory_through_a_link_then_the_link_moved(workspace, str(tmp_path / "outside"))
    await _unpack_where_the_host_is_the_session(workspace, str(workspace), stream)
    assert (workspace / "d1" / "d").stat().st_mtime == 0


async def test_a_directory_standing_at_a_file_member_s_name_stays_and_the_put_fails(tmp_path: Path) -> None:
    source, landing = tmp_path / "source", tmp_path / "landing"
    source.mkdir()
    (source / "entry").write_bytes(b"laid")
    (landing / "entry").mkdir(parents=True)
    (landing / "entry" / "kept").write_bytes(b"kept")
    with pytest.raises(SandboxError, match=r"sandbox put_file\(directory=True\) failed for .*landing"):
        await _unpack_where_the_host_is_the_session(tmp_path, str(landing), await pack_host_directory(str(source)))
    assert (landing / "entry" / "kept").read_bytes() == b"kept"


@pytest.mark.parametrize("kind", [tarfile.REGTYPE, tarfile.FIFOTYPE], ids=["file", "fifo"])
async def test_a_member_named_through_a_link_and_a_dot_lands_on_the_link_s_directory_and_the_link_stays(
    tmp_path: Path, kind: bytes
) -> None:
    (tmp_path / "d").mkdir()
    (tmp_path / "d" / "kept").write_bytes(b"kept")
    (tmp_path / "a").symlink_to("d")
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        member = tarfile.TarInfo("./a/.")
        member.type = kind
        archive.addfile(member, io.BytesIO(b""))
    with pytest.raises(SandboxError, match=r"sandbox put_file\(directory=True\) failed for"):
        await _unpack_where_the_host_is_the_session(tmp_path, str(tmp_path), buffer.getvalue())
    assert os.readlink(tmp_path / "a") == "d"
    assert os.listdir(tmp_path / "d") == ["kept"]


async def test_a_stream_that_is_no_tar_is_the_base_error_naming_the_directory(tmp_path: Path) -> None:
    with pytest.raises(SandboxError, match=r"sandbox put_file\(directory=True\) failed for .*landing"):
        await _unpack_where_the_host_is_the_session(tmp_path, str(tmp_path / "landing"), b"no tar at all" * 100)


async def test_a_directory_that_cannot_be_read_is_the_base_error_naming_it(tmp_path: Path) -> None:
    with pytest.raises(SandboxError, match=r"sandbox get_file\(directory=True\) failed for .*gone"):
        await pack_host_directory(str(tmp_path / "gone"))


async def test_a_link_member_the_host_cannot_make_fails_the_put(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "closed").mkdir()
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        member = tarfile.TarInfo("./closed/new")
        member.type, member.linkname = tarfile.SYMTYPE, "target"
        archive.addfile(member)
    make_link = os.symlink
    refused: list[str] = []

    # The host's refusal of the link, given whatever user the test runs as: root writes past a mode of 0o555.
    def refuse_at_the_link(target: str, path: str, *, dir_fd: int) -> None:
        if os.path.samestat(os.fstat(dir_fd), (tmp_path / "closed").stat()):
            refused.append(path)
            raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), path)
        make_link(target, path, dir_fd=dir_fd)

    monkeypatch.setattr(os, "symlink", refuse_at_the_link)
    with pytest.raises(SandboxError, match=r"sandbox put_file\(directory=True\) failed for"):
        await _unpack_where_the_host_is_the_session(tmp_path, str(tmp_path), buffer.getvalue())
    assert refused
    assert os.listdir(tmp_path / "closed") == []


@pytest.mark.parametrize("step", ["chmod", "utime"])
async def test_a_member_whose_mode_or_time_the_host_refuses_fails_the_put(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    source, landing = tmp_path / "source", tmp_path / "landing"
    source.mkdir()
    (source / "entry").write_bytes(b"laid")
    stream = await pack_host_directory(str(source))
    refused = getattr(os, step)

    def refuse_at_the_entry(path: str, *args: object, **kwargs: object) -> None:
        if stat.S_ISREG(os.stat(path).st_mode):
            raise PermissionError(errno.EPERM, os.strerror(errno.EPERM), path)
        refused(path, *args, **kwargs)

    monkeypatch.setattr(os, step, refuse_at_the_entry)
    with pytest.raises(SandboxError, match=r"sandbox put_file\(directory=True\) failed for .*landing"):
        await _unpack_where_the_host_is_the_session(tmp_path, str(landing), stream)
