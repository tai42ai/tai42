"""The tar stream of a directory transfer read whole, or refused."""

from __future__ import annotations

import io
import tarfile

import pytest
from tai42_contract.sandbox import SandboxError, SandboxNotATarStreamError

from tai42_kit.sandbox.session_marker import without_marker
from tai42_kit.sandbox.tar_stream import check_tar_stream, tar_members

_NAMES = ["a", "b", "c"]
# Each member is its header block and one block of data.
_MEMBER_SIZE = 2 * tarfile.BLOCKSIZE


def _tar() -> bytes:
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as archive:
        for name in _NAMES:
            member = tarfile.TarInfo(name)
            member.size = 1
            archive.addfile(member, io.BytesIO(b"x"))
    return stream.getvalue()


def _corrupt(stream: bytes, *, member: int) -> bytes:
    """``stream`` with one byte of the header of its ``member``-th member changed."""
    at = member * _MEMBER_SIZE
    return stream[:at] + b"z" + stream[at + 1 :]


_UNREADABLE = [
    pytest.param(_corrupt(_tar(), member=0), id="the-first-header-corrupt"),
    pytest.param(_corrupt(_tar(), member=1), id="a-later-header-corrupt"),
    pytest.param(_corrupt(_tar(), member=2), id="the-last-header-corrupt"),
    pytest.param(_tar()[: _MEMBER_SIZE + 100], id="cut-in-a-later-header"),
    pytest.param(_tar()[: _MEMBER_SIZE + 600], id="cut-in-a-later-member-s-data"),
]


@pytest.mark.parametrize("stream", _UNREADABLE)
def test_a_tar_with_a_part_that_cannot_be_read_is_no_tar(stream: bytes) -> None:
    with pytest.raises(tarfile.TarError):
        tar_members(stream)


@pytest.mark.parametrize("stream", _UNREADABLE)
def test_a_directory_put_of_one_is_refused(stream: bytes) -> None:
    with pytest.raises(SandboxNotATarStreamError, match=r"^the directory transfer is not a tar stream: "):
        check_tar_stream(stream)


@pytest.mark.parametrize("stream", _UNREADABLE)
def test_a_directory_get_of_one_fails(stream: bytes) -> None:
    with pytest.raises(SandboxError, match=r"^get_file: the directory transfer is not a tar stream: "):
        without_marker(stream, target="/ws", root="/ws")


@pytest.mark.parametrize(
    "stream",
    [
        pytest.param(_tar(), id="ended-by-its-end-blocks"),
        pytest.param(_tar()[: 3 * _MEMBER_SIZE], id="ended-at-a-member-s-end"),
        pytest.param(_tar()[: 3 * _MEMBER_SIZE + tarfile.BLOCKSIZE] + b"after", id="bytes-after-its-end-block"),
    ],
)
def test_a_whole_tar_gives_every_member(stream: bytes) -> None:
    assert [member.name for member in tar_members(stream)] == _NAMES


def test_a_tar_of_no_member_gives_none() -> None:
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w"):
        pass
    assert tar_members(stream.getvalue()) == []
