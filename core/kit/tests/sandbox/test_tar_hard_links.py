"""A directory put's hard links, each rewritten as a copy of the member it names."""

from __future__ import annotations

import io
import os
import subprocess
import tarfile
from pathlib import Path

import pytest
from tai42_contract.sandbox import SandboxPutFileBoundError, SandboxRefusedError

from tai42_kit.sandbox.conformance_harness import tar_of
from tai42_kit.sandbox.tar_hard_links import hard_links_as_copies
from tai42_kit.sandbox.tar_stream import tar_members

_NO_LIMIT = 1 << 30


def _rewritten(stream: bytes, *, limit: int = _NO_LIMIT) -> bytes:
    return hard_links_as_copies(tar_members(stream), stream, limit=limit)


def _contents(stream: bytes) -> list[tuple[str, bytes, bytes | str]]:
    """Each member's name and type, with a file's bytes or a link's target."""
    with tarfile.open(fileobj=io.BytesIO(stream), mode="r:") as archive:
        contents: list[tuple[str, bytes, bytes | str]] = []
        for member in archive.getmembers():
            body = archive.extractfile(member) if member.isreg() else None
            contents.append((member.name, member.type, member.linkname if body is None else body.read()))
        return contents


def _tar(*members: tuple[tarfile.TarInfo, bytes], pax_headers: dict[str, str] | None = None) -> bytes:
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w", pax_headers=pax_headers) as archive:
        for member, body in members:
            archive.addfile(member, io.BytesIO(body))
    return stream.getvalue()


def _member(name: str, kind: bytes, **fields: int | str) -> tarfile.TarInfo:
    member = tarfile.TarInfo(name)
    member.type = kind
    for field, value in fields.items():
        setattr(member, field, value)
    return member


def test_a_stream_without_a_hard_link_is_passed_on_as_it_is() -> None:
    stream = tar_of(("dir", "d", None), ("file", "d/f", b"f"), ("sym", "l", "d/f"), ("fifo", "p", None))
    assert _rewritten(stream) is stream


@pytest.mark.parametrize(
    ("source", "body"),
    [
        (_member("s", tarfile.REGTYPE, size=700, mode=0o600, mtime=1), b"f" * 700),
        (_member("s", tarfile.SYMTYPE, linkname="away/target", mode=0o777, mtime=1), b""),
        (_member("s", tarfile.FIFOTYPE, mode=0o600, mtime=1), b""),
    ],
    ids=["a-file", "a-symbolic-link", "a-fifo"],
)
def test_a_copy_is_the_link_s_own_entry_with_what_its_source_holds(source: tarfile.TarInfo, body: bytes) -> None:
    owner: dict[str, int | str] = {"uid": 7, "gid": 8, "uname": "alice", "gname": "acme"}
    link = _member("h", tarfile.LNKTYPE, linkname="s", mode=0o4755, mtime=1234, **owner)
    stream = _rewritten(_tar((source, body), (link, b"")))

    _, copy = tar_members(stream)
    assert (copy.name, copy.mode, copy.mtime) == ("h", 0o4755, 1234)
    assert (copy.uid, copy.gid, copy.uname, copy.gname) == (7, 8, "alice", "acme")
    assert (copy.type, copy.size, copy.linkname) == (source.type, len(body), source.linkname)
    first, second = _contents(stream)
    assert second == ("h", *first[1:])


@pytest.mark.parametrize(
    ("entries", "copied"),
    [
        ((("file", "f", b"old"), ("file", "f", b"new"), ("hard", "h", "f")), ("h", b"new")),
        ((("file", "a", b"a"), ("hard", "b", "a"), ("hard", "c", "b")), ("c", b"a")),
        ((("file", "f", b"f"), ("hard", "f", "f")), ("f", b"f")),
        ((("file", "./sub/f", b"f"), ("hard", "h", "sub/f")), ("h", b"f")),
        ((("file", "sub/f", b"f"), ("hard", "h", "./sub/f")), ("h", b"f")),
        ((("file", "sub/f", b"f"), ("hard", "h", "/sub/f")), ("h", b"f")),
    ],
    ids=[
        "the-last-member-of-the-name",
        "a-hard-link-to-a-hard-link",
        "a-hard-link-to-its-own-name",
        "a-source-named-from-the-directory",
        "a-target-named-from-the-directory",
        "a-target-named-with-a-leading-slash",
    ],
)
def test_a_hard_link_copies_the_last_member_its_target_names(
    entries: tuple[tuple[str, str, bytes | str | None], ...], copied: tuple[str, bytes]
) -> None:
    name, body = copied
    contents = _contents(_rewritten(tar_of(*entries)))
    assert len(contents) == len(entries)
    assert contents[-1] == (name, tarfile.REGTYPE, body)


def test_every_byte_of_the_other_members_of_a_tar_command_s_stream_passes_through(tmp_path: Path) -> None:
    long_name = "n" * 150
    (tmp_path / "f").write_bytes(b"shared" * 200)
    (tmp_path / "h").hardlink_to(tmp_path / "f")
    (tmp_path / long_name).write_bytes(b"long")
    (tmp_path / "last").write_bytes(b"last")
    command = ["tar", "--format=pax", "-cf", "-", "-C", str(tmp_path), "f", "h", long_name, "last"]
    # Without it macOS's tar adds a member of its own beside each file.
    environment = {**os.environ, "COPYFILE_DISABLE": "1"}
    stream = subprocess.run(command, capture_output=True, check=True, env=environment).stdout
    source, link, after, _ = tar_members(stream)
    assert link.islnk()

    rewritten = _rewritten(stream)
    copy_end = next(member.offset for member in tar_members(rewritten) if member.name == long_name)
    with tarfile.open(fileobj=io.BytesIO(stream), mode="r:") as archive:
        archive.getmembers()
        end = archive.offset
    assert rewritten[: link.offset] == stream[: link.offset]
    assert rewritten[copy_end:] == stream[after.offset : end] + tarfile.NUL * tarfile.BLOCKSIZE * 2
    assert _contents(rewritten) == [
        ("f", source.type, b"shared" * 200),
        ("h", source.type, b"shared" * 200),
        (long_name, source.type, b"long"),
        ("last", source.type, b"last"),
    ]


def test_a_global_header_stays_at_its_place() -> None:
    first = tar_of(("file", "f", b"f"))[: 2 * tarfile.BLOCKSIZE]
    link = _member("h", tarfile.LNKTYPE, linkname="f")
    with_header = _tar((link, b""), pax_headers={"mtime": "77"})
    header = with_header[: 2 * tarfile.BLOCKSIZE]
    assert header[156:157] == tarfile.XGLTYPE

    rewritten = _rewritten(first + with_header)
    assert rewritten.startswith(first + header)
    assert [(member.name, member.mtime) for member in tar_members(rewritten)] == [("f", 0), ("h", 77)]


@pytest.mark.parametrize(
    ("entries", "target"),
    [
        ((("hard", "h", "missing"),), "missing"),
        ((("dir", "d", None), ("hard", "h", "d")), "d"),
        ((("hard", "h", "f"), ("file", "f", b"f")), "f"),
        ((("file", "f", b"f"), ("hard", "h", "../f")), "../f"),
    ],
    ids=["to-nothing", "to-a-directory", "to-a-member-after-it", "to-a-name-no-member-lays"],
)
def test_a_hard_link_to_no_file_link_or_fifo_before_it_is_refused(
    entries: tuple[tuple[str, str, bytes | str | None], ...], target: str
) -> None:
    with pytest.raises(SandboxRefusedError) as refused:
        _rewritten(tar_of(*entries))
    assert type(refused.value) is SandboxRefusedError
    assert str(refused.value) == (
        f"tar member h is a hard link to {target}, which no file, link or fifo of the tar before it lays"
    )


def test_a_rewritten_stream_may_be_as_long_as_the_limit() -> None:
    stream = tar_of(("file", "f", b"f"), ("hard", "h", "f"))
    size = len(_rewritten(stream))
    assert len(_rewritten(stream, limit=size)) == size
    with pytest.raises(SandboxPutFileBoundError) as refused:
        _rewritten(stream, limit=size - 1)
    assert refused.value.size == size


def test_no_copy_is_built_past_the_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    target = "t" * (2 << 20)
    stream = tar_of(("sym", "s", target), *(("hard", f"h{n}", "s") for n in range(3000)))
    members = tar_members(stream)
    source, first_link = members[0], members[1]
    # The source's header is as long as each copy's.
    header_size = first_link.offset - source.offset
    limit = 4 * header_size
    built: list[str] = []
    tobuf = tarfile.TarInfo.tobuf

    def counted(member: tarfile.TarInfo, *args: object, **kwargs: object) -> bytes:
        built.append(member.name)
        return tobuf(member, *args, **kwargs)  # pyright: ignore[reportArgumentType]

    monkeypatch.setattr(tarfile.TarInfo, "tobuf", counted)
    with pytest.raises(SandboxPutFileBoundError) as refused:
        hard_links_as_copies(members, stream, limit=limit)
    assert limit < refused.value.size <= limit + header_size
    assert len(built) <= limit // header_size + 1


def _sparse(name: str, *, stated_size: int) -> bytes:
    """The blocks of a pax sparse file named ``name`` that holds nothing and states ``stated_size``."""
    member = tarfile.TarInfo(name)
    sparse_map = b"0\n".ljust(tarfile.BLOCKSIZE, tarfile.NUL)
    member.size = len(sparse_map)
    member.pax_headers = {
        "GNU.sparse.major": "1",
        "GNU.sparse.minor": "0",
        "GNU.sparse.name": name,
        "GNU.sparse.realsize": str(stated_size),
    }
    return member.tobuf(tarfile.PAX_FORMAT) + sparse_map


def test_a_sparse_source_is_counted_by_its_stated_size_before_it_is_read(monkeypatch: pytest.MonkeyPatch) -> None:
    stream = _sparse("s", stated_size=1 << 40) + tar_of(("hard", "h", "s"))
    assert tar_members(stream)[0].size == 1 << 40
    read: list[str] = []

    def counted(archive: tarfile.TarFile, member: tarfile.TarInfo) -> None:
        read.append(member.name)

    monkeypatch.setattr(tarfile.TarFile, "extractfile", counted)
    with pytest.raises(SandboxPutFileBoundError) as refused:
        _rewritten(stream, limit=1 << 20)
    assert refused.value.size > 1 << 40
    assert read == []


def test_a_sparse_source_stating_a_size_below_zero_leaves_the_limit_in_force() -> None:
    body = b"f" * 4096
    stream = _sparse("s", stated_size=-(1 << 40)) + tar_of(("hard", "h", "s"), ("file", "f", body), ("hard", "g", "f"))
    limit = len(stream)
    with pytest.raises(SandboxPutFileBoundError) as refused:
        _rewritten(stream, limit=limit)
    assert limit < refused.value.size <= limit + len(body) + tarfile.BLOCKSIZE


def test_a_sparse_source_is_copied_with_its_holes_filled() -> None:
    stream = _sparse("s", stated_size=700) + tar_of(("hard", "h", "s"))
    assert _contents(_rewritten(stream))[1] == ("h", tarfile.REGTYPE, bytes(700))
