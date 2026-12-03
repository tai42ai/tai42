"""A host provider's answer of what is at a path, and its transfer of a regular file, anything else refused."""

from __future__ import annotations

import asyncio
import errno
import os
from pathlib import Path

import pytest
from tai42_contract.sandbox import (
    SandboxError,
    SandboxFileNotFoundError,
    SandboxIsADirectoryError,
)

from tai42_kit.sandbox.host_files import read_host_file, stat_host_path, write_host_file
from tai42_kit.sandbox.session import PathEntry

# A refusal of a special file returns at once; a transfer that blocked on one would outlast this.
_AT_ONCE_SECONDS = 1.0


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


async def test_a_write_through_a_link_to_a_file_writes_its_target(root: str) -> None:
    Path(root, "real.txt").write_bytes(b"old")
    os.symlink("real.txt", os.path.join(root, "link.txt"))
    await write_host_file(os.path.join(root, "link.txt"), b"new")
    assert Path(root, "real.txt").read_bytes() == b"new"
    assert os.path.islink(os.path.join(root, "link.txt"))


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
        await asyncio.wait_for(read_host_file(os.path.join(root, "pipe")), _AT_ONCE_SECONDS)
    assert _no_reader_on(fifo)


async def test_a_write_to_a_fifo_with_no_reader_is_refused_at_once_and_leaves_no_writer(root: str) -> None:
    fifo = os.path.join(root, "pipe")
    os.mkfifo(fifo)
    with pytest.raises(SandboxError, match=rf"^sandbox path '{fifo}' is not a regular file$"):
        await asyncio.wait_for(write_host_file(os.path.join(root, "pipe"), b"bytes"), _AT_ONCE_SECONDS)
    assert _no_writer_on(fifo)


async def test_a_fifo_with_a_peer_is_refused_on_either_verb_and_nothing_moves(root: str) -> None:
    fifo = os.path.join(root, "pipe")
    os.mkfifo(fifo)
    # Read and write at once: the FIFO has a reader and a writer for the transfers to find.
    peer = os.open(fifo, os.O_RDWR | os.O_NONBLOCK)
    try:
        with pytest.raises(SandboxError, match=rf"^sandbox path '{fifo}' is not a regular file$"):
            await asyncio.wait_for(read_host_file(os.path.join(root, "pipe")), _AT_ONCE_SECONDS)
        with pytest.raises(SandboxError, match=rf"^sandbox path '{fifo}' is not a regular file$"):
            await asyncio.wait_for(write_host_file(os.path.join(root, "pipe"), b"bytes"), _AT_ONCE_SECONDS)
        with pytest.raises(BlockingIOError):
            os.read(peer, 1)
    finally:
        os.close(peer)
