"""A directory as a tar stream and back: what travels, what a local entry becomes, what is refused."""

from __future__ import annotations

import io
import os
import socket
import tarfile
from collections.abc import Iterator
from pathlib import Path

import pytest

from tai42_cli.commands._directory_tar import CHUNK_BYTES, tar_chunks, unpack_tar


def _records(tar: bytes) -> Iterator[bytes]:
    yield from (tar[at : at + tarfile.RECORDSIZE] for at in range(0, len(tar), tarfile.RECORDSIZE))


def _members(chunks: Iterator[bytes]) -> dict[str, tarfile.TarInfo]:
    with tarfile.open(fileobj=io.BytesIO(b"".join(chunks)), mode="r:") as archive:
        return {member.name: member for member in archive.getmembers()}


def _tar(*members: tuple[tarfile.TarInfo, bytes]) -> Iterator[bytes]:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for member, data in members:
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
    return _records(buffer.getvalue())


def _member(name: str, data: bytes = b"", *, kind: bytes = tarfile.REGTYPE, link: str = "", mtime: int = 0):
    info = tarfile.TarInfo(name)
    info.type, info.linkname, info.mtime = kind, link, mtime
    return info, data


def test_a_directory_comes_back_as_it_was(tmp_path: Path) -> None:
    source = tmp_path / "source"
    (source / "deep" / "er").mkdir(parents=True)
    (source / "empty").mkdir()
    (source / "deep" / "er" / "large").write_bytes(os.urandom(3 * CHUNK_BYTES + 7))
    (source / "a.sh").write_bytes(b"a")
    (source / "a.sh").chmod(0o755)
    (source / "link").symlink_to("deep/er/large")
    (source / ("n" * 200)).write_bytes(b"")
    for folder in ("deep/er", "deep", "empty"):
        os.utime(source / folder, (1_000_000, 1_000_000))

    landed = tmp_path / "landed"
    unpack_tar(_records(b"".join(tar_chunks(source))), landed)

    names = {str(path.relative_to(source)) for path in source.rglob("*")}
    assert {str(path.relative_to(landed)) for path in landed.rglob("*")} == names
    assert (landed / "deep/er/large").read_bytes() == (source / "deep/er/large").read_bytes()
    assert (landed / "a.sh").stat().st_mode & 0o777 == 0o755
    assert os.readlink(landed / "link") == "deep/er/large"
    assert [(landed / folder).stat().st_mtime for folder in ("deep/er", "deep", "empty")] == [1_000_000] * 3


def test_an_empty_directory_is_a_tar_with_no_member(tmp_path: Path) -> None:
    assert _members(tar_chunks(tmp_path)) == {}


def test_every_name_of_a_hard_linked_file_is_a_file(tmp_path: Path) -> None:
    (tmp_path / "one").write_bytes(b"same")
    os.link(tmp_path / "one", tmp_path / "two")
    assert {name: (member.type, member.size) for name, member in _members(tar_chunks(tmp_path)).items()} == {
        "one": (tarfile.REGTYPE, 4),
        "two": (tarfile.REGTYPE, 4),
    }


def test_small_entries_share_a_chunk_and_a_large_file_is_sent_in_pieces(tmp_path: Path) -> None:
    for number in range(20):
        (tmp_path / str(number)).write_bytes(b"x")
    assert len(list(tar_chunks(tmp_path))) == 1
    (tmp_path / "large").write_bytes(bytes(10 * CHUNK_BYTES))
    assert max(map(len, tar_chunks(tmp_path))) < 3 * CHUNK_BYTES


def test_an_entry_a_tar_cannot_hold_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A socket's path is bounded shorter than a test's directory may be: it is bound by its name here.
    monkeypatch.chdir(tmp_path)
    with socket.socket(socket.AF_UNIX) as door:
        door.bind("door")
        with pytest.raises(OSError, match="door is neither a file"):
            list(tar_chunks(tmp_path))


def test_a_file_that_shrinks_while_it_is_read_is_refused(tmp_path: Path) -> None:
    large = tmp_path / "large"
    large.write_bytes(bytes(5 * CHUNK_BYTES))
    chunks = tar_chunks(tmp_path)
    next(chunks)
    os.truncate(large, CHUNK_BYTES)
    with pytest.raises(OSError, match="large shrank while it was read"):
        list(chunks)


def test_an_entry_at_a_member_s_path_is_replaced_and_the_rest_left(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.write_bytes(b"outside")
    here = tmp_path / "here"
    (here / "kept").mkdir(parents=True)
    (here / "kept" / "own").write_bytes(b"own")
    (here / "file").write_bytes(b"old")
    (here / "inner").symlink_to("file")
    (here / "outer").symlink_to(outside)
    (here / "folder").write_bytes(b"a file where a directory comes")
    (here / "link").write_bytes(b"a file where a link comes")

    unpack_tar(
        _tar(
            _member("kept", kind=tarfile.DIRTYPE),
            _member("inner", b"inner"),
            _member("outer", b"outer"),
            _member("file", b"new"),
            _member("folder", kind=tarfile.DIRTYPE),
            _member("folder/in", b"in"),
            _member("link", kind=tarfile.SYMTYPE, link="file"),
        ),
        here,
    )

    assert outside.read_bytes() == b"outside"
    read = {name: (here / name).read_bytes() for name in ("inner", "outer", "file", "folder/in", "kept/own")}
    assert read == {"inner": b"inner", "outer": b"outer", "file": b"new", "folder/in": b"in", "kept/own": b"own"}
    assert not (here / "inner").is_symlink()
    assert not (here / "outer").is_symlink()
    assert os.readlink(here / "link") == "file"


def test_a_member_outside_is_refused_and_what_stands_there_is_kept(tmp_path: Path) -> None:
    (tmp_path / "evil").write_bytes(b"mine")
    here = tmp_path / "here"
    with pytest.raises(tarfile.OutsideDestinationError):
        unpack_tar(_tar(_member("ok", b"ok"), _member("../evil", b"theirs"), _member("after", b"after")), here)
    assert (tmp_path / "evil").read_bytes() == b"mine"
    assert [path.name for path in here.iterdir()] == ["ok"]


def test_a_member_through_a_folder_link_leading_outside_is_refused_and_the_outside_folder_kept(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "own").write_bytes(b"own")
    here = tmp_path / "here"
    here.mkdir()
    (here / "away").symlink_to(outside)
    with pytest.raises(tarfile.OutsideDestinationError):
        unpack_tar(_tar(_member("away/theirs", b"theirs")), here)
    assert {path.name: path.read_bytes() for path in outside.iterdir()} == {"own": b"own"}


def test_a_member_through_a_folder_link_leading_inside_lands_in_the_linked_folder(tmp_path: Path) -> None:
    (tmp_path / "real").mkdir()
    (tmp_path / "alias").symlink_to("real")
    unpack_tar(_tar(_member("alias/file", b"file")), tmp_path)
    assert (tmp_path / "real" / "file").read_bytes() == b"file"
    assert (tmp_path / "alias").is_symlink()


def test_a_hard_link_member_naming_a_link_leading_outside_is_refused(tmp_path: Path) -> None:
    secret = tmp_path / "secret"
    secret.write_bytes(b"secret")
    here = tmp_path / "here"
    here.mkdir()
    (here / "away").symlink_to(secret)
    with pytest.raises(tarfile.LinkOutsideDestinationError):
        unpack_tar(_tar(_member("copy", kind=tarfile.LNKTYPE, link="away")), here)
    assert secret.read_bytes() == b"secret"
    assert sorted(path.name for path in tmp_path.iterdir()) == ["here", "secret"]
    assert [path.name for path in here.iterdir()] == ["away"]


@pytest.mark.parametrize("standing", ["file", "link"])
def test_a_refused_member_leaves_what_stands_at_its_path(tmp_path: Path, standing: str) -> None:
    entry = tmp_path / "entry"
    if standing == "file":
        entry.write_bytes(b"mine")
    else:
        entry.symlink_to("/mine")
    with pytest.raises(tarfile.AbsoluteLinkError):
        unpack_tar(_tar(_member("entry", kind=tarfile.SYMTYPE, link="/theirs")), tmp_path)
    if standing == "file":
        assert entry.read_bytes() == b"mine"
    else:
        assert os.readlink(entry) == "/mine"


def test_a_hard_link_member_lands_as_the_file_it_names(tmp_path: Path) -> None:
    (tmp_path / "two").write_bytes(b"old")
    unpack_tar(_tar(_member("one", b"same"), _member("two", kind=tarfile.LNKTYPE, link="one")), tmp_path)
    assert (tmp_path / "two").read_bytes() == b"same"


def test_a_stream_that_fails_raises_its_own_error(tmp_path: Path) -> None:
    def failing() -> Iterator[bytes]:
        yield next(_tar(_member("large", bytes(5 * tarfile.RECORDSIZE))))
        raise ConnectionResetError("dropped")

    with pytest.raises(ConnectionResetError, match="dropped"):
        unpack_tar(failing(), tmp_path)
