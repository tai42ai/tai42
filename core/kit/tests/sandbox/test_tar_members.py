"""A directory transfer's tar members: where each lands before a put, and a stream passed on without some of them."""

from __future__ import annotations

import asyncio
import io
import os
import subprocess
import tarfile
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from tai42_contract.sandbox import (
    SESSION_MARKER_NAME,
    SandboxError,
    SandboxPlatformPathError,
    SandboxRefusedError,
    SandboxTarMemberOutsideWorkspaceError,
)

from tai42_kit.sandbox.host_files import stat_host_path
from tai42_kit.sandbox.session import PathEntry
from tai42_kit.sandbox.tar_members import check_tar_members, filter_tar_members, walk_member_landing
from tai42_kit.sandbox.tar_stream import tar_members
from tai42_kit.time_testing import WAIT_TIMEOUT_S, park_until

type _Entry = tuple[str, bytes, str]

_FILE, _DIR, _SYM, _HARD, _FIFO = (
    tarfile.REGTYPE,
    tarfile.DIRTYPE,
    tarfile.SYMTYPE,
    tarfile.LNKTYPE,
    tarfile.FIFOTYPE,
)


def _tar(*entries: _Entry, tar_format: int = tarfile.GNU_FORMAT) -> bytes:
    """A tar of ``(name, type, value)`` entries: a file's content, a link's target, nothing for another type."""
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w", format=tar_format) as archive:
        for name, kind, value in entries:
            member = tarfile.TarInfo(name)
            member.type = kind
            if kind == _FILE:
                member.size = len(value.encode())
                archive.addfile(member, io.BytesIO(value.encode()))
            else:
                member.linkname = value
                archive.addfile(member)
    return stream.getvalue()


def _unpack(stream: bytes, path: str) -> None:
    """Unpack ``stream`` in ``path`` by an extraction that contains nothing itself."""
    with tarfile.open(fileobj=io.BytesIO(stream), mode="r:") as archive:
        archive.extractall(path, filter="fully_trusted")  # noqa: S202 — the check under test has contained the stream


# -- Where each member of a put lands ------------------------------------------


class _Workspace:
    """A workspace on the host, a marker, a directory, a file and links in it, and files beside it."""

    def __init__(self, tmp_path: Path) -> None:
        self.root = Path(os.path.realpath(tmp_path)) / "ws"
        (self.root / "sub").mkdir(parents=True)
        (self.root / SESSION_MARKER_NAME).write_text("platform")
        (self.root / "inside.txt").write_text("inside")
        (self.root / "rootlink").symlink_to(".")
        (self.root / "mark").symlink_to(SESSION_MARKER_NAME)
        (self.root / "out").symlink_to("../beside")
        self.beside = self.root.parent / "beside"
        self.beside.mkdir()
        (self.beside / "secret").write_text("secret")
        self.asked: list[str] = []

    async def stat(self, path: str) -> PathEntry | None:
        self.asked.append(path)
        return stat_host_path(path)

    async def check(self, *entries: _Entry, at: str = ".") -> None:
        path = os.path.normpath(self.root / at)
        await check_tar_members(tar_members(_tar(*entries)), path=path, root=str(self.root), stat=self.stat)

    async def put(self, stream: bytes, *, at: str = ".") -> None:
        """The stream checked, then unpacked."""
        path = os.path.normpath(self.root / at)
        await check_tar_members(tar_members(stream), path=path, root=str(self.root), stat=self.stat)
        _unpack(stream, path)


@pytest.fixture
def workspace(tmp_path: Path) -> _Workspace:
    return _Workspace(tmp_path)


_FIRST: _Entry = ("first.txt", _FILE, "lands first")

_OUTSIDE = [
    pytest.param([("../x", _FILE, "x")], id="a-parent-step"),
    pytest.param([("sub/../../x", _FILE, "x")], id="a-parent-step-past-a-directory"),
    pytest.param([("..", _DIR, "")], id="the-parent-itself"),
    pytest.param([("../x", _SYM, "y")], id="a-symbolic-link-placed-outside"),
    pytest.param([("../x", _FIFO, "")], id="a-fifo-placed-outside"),
    pytest.param([("/x", _FILE, "x")], id="an-absolute-name"),
    pytest.param([("/x", _SYM, "y")], id="an-absolute-link-name"),
    pytest.param([("..", _SYM, "y")], id="a-symbolic-link-named-by-the-parent"),
    pytest.param([("sub/../..", _SYM, "y")], id="a-symbolic-link-named-by-a-parent-step-past-a-directory"),
    pytest.param([("../.", _SYM, "y")], id="a-symbolic-link-named-by-the-parent-and-a-dot"),
    pytest.param([("/", _SYM, "y")], id="a-symbolic-link-named-by-the-absolute-root"),
    pytest.param([("/.", _SYM, "y")], id="a-symbolic-link-named-by-the-absolute-root-and-a-dot"),
    pytest.param([("out/x", _FILE, "x")], id="through-the-workspace-s-link"),
    pytest.param([("out", _DIR, "")], id="a-directory-at-the-workspace-s-link"),
    pytest.param([("out/.", _SYM, "y")], id="a-symbolic-link-named-by-the-workspace-s-link-and-a-dot"),
    pytest.param([("out/./.", _SYM, "y")], id="a-symbolic-link-named-by-the-workspace-s-link-and-two-dots"),
    pytest.param([("out/./", _SYM, "y")], id="a-symbolic-link-named-by-the-workspace-s-link-a-dot-and-a-slash"),
    pytest.param([("l", _SYM, "/etc"), ("l/x", _FILE, "x")], id="through-the-tar-s-link"),
    pytest.param([("l", _SYM, "sub"), ("l", _SYM, "/etc"), ("l/x", _FILE, "x")], id="through-the-last-link-of-a-name"),
    pytest.param([("new/l", _SYM, "/etc"), ("new/l/x", _FILE, "x")], id="through-a-link-in-a-directory-the-tar-makes"),
    pytest.param([("l", _SYM, "sub/deep"), ("l/../../x", _FILE, "x")], id="stepping-up-past-a-link-the-tar-makes"),
]


@pytest.mark.parametrize("entries", _OUTSIDE)
async def test_a_member_landing_outside_is_refused_by_its_name(workspace: _Workspace, entries: list[_Entry]) -> None:
    with pytest.raises(SandboxTarMemberOutsideWorkspaceError) as refused:
        await workspace.put(_tar(_FIRST, *entries))
    assert str(refused.value) == f"tar member {entries[-1][0]} leaves the workspace"
    assert not (workspace.root / "first.txt").exists()


async def test_a_member_stepping_out_of_a_put_s_directory_into_the_workspace_lands(workspace: _Workspace) -> None:
    await workspace.put(_tar(("../x", _FILE, "x")), at="sub")
    assert (workspace.root / "x").read_text() == "x"


_AT_THE_MARKER = [
    pytest.param([(SESSION_MARKER_NAME, _FILE, "forged")], id="by-name"),
    pytest.param([(f"./{SESSION_MARKER_NAME}", _FILE, "forged")], id="by-a-dotted-name"),
    pytest.param([(f"/{SESSION_MARKER_NAME}", _FILE, "forged")], id="by-an-absolute-name"),
    pytest.param([(f"sub/../{SESSION_MARKER_NAME}/", _SYM, "x")], id="by-a-link-s-name-with-a-trailing-slash"),
    pytest.param([(f"rootlink/{SESSION_MARKER_NAME}", _FILE, "forged")], id="through-the-workspace-s-link"),
    pytest.param([("x", _SYM, "."), (f"x/{SESSION_MARKER_NAME}", _FILE, "forged")], id="through-the-tar-s-link"),
    pytest.param([("mark/.", _SYM, "x")], id="a-link-named-by-the-workspace-s-link-to-it-and-a-dot"),
    pytest.param([(f"{SESSION_MARKER_NAME}/.", _FILE, "forged")], id="by-its-name-and-a-dot"),
    pytest.param([(f"{SESSION_MARKER_NAME}/x/..", _FILE, "forged")], id="by-a-step-up-from-under-it"),
    pytest.param([(f"inside.txt/x/../../{SESSION_MARKER_NAME}", _FILE, "forged")], id="by-steps-up-from-under-a-file"),
    pytest.param(
        [("l", _SYM, "sub/deep"), (f"l/../{SESSION_MARKER_NAME}", _FILE, "forged")],
        id="by-a-step-up-past-a-link-the-tar-makes",
    ),
]


@pytest.mark.parametrize("entries", _AT_THE_MARKER)
async def test_a_member_landing_at_the_marker_is_refused_by_its_name(
    workspace: _Workspace, entries: list[_Entry]
) -> None:
    with pytest.raises(SandboxPlatformPathError) as refused:
        await workspace.put(_tar(_FIRST, *entries))
    assert str(refused.value) == f"path {entries[-1][0]} is the platform's"
    assert (workspace.root / SESSION_MARKER_NAME).read_text() == "platform"
    assert not (workspace.root / "first.txt").exists()


@pytest.mark.parametrize(
    ("name", "landing"),
    [
        ("l/../x", "x"),
        ("l/x/../y", "sub/deep/y"),
        ("./l/../sub/./x", "sub/x"),
        ("inside.txt/../x", "x"),
        ("missing/../x", "x"),
        ("l/..", "."),
    ],
)
async def test_a_member_s_parent_steps_are_taken_out_of_its_name_before_its_links_are_followed(
    workspace: _Workspace, name: str, landing: str
) -> None:
    (workspace.root / "sub/deep").mkdir()
    (workspace.root / "l").symlink_to("sub/deep")
    root = str(workspace.root)
    landed, _ = await walk_member_landing(name, directory=False, path=root, root=root, stat=workspace.stat)
    assert landed == os.path.normpath(workspace.root / landing)


async def test_the_marker_s_name_in_a_deeper_directory_is_any_file(workspace: _Workspace) -> None:
    await workspace.put(_tar((SESSION_MARKER_NAME, _FILE, "mine")), at="sub")
    assert (workspace.root / "sub" / SESSION_MARKER_NAME).read_text() == "mine"


async def test_a_symbolic_link_is_carried_whatever_it_points_at(workspace: _Workspace) -> None:
    await workspace.put(
        _tar(("bin/python", _SYM, "/usr/bin/python3"), ("up", _SYM, "../../x"), ("mark", _SYM, "inside.txt"))
    )
    assert os.readlink(workspace.root / "bin/python") == "/usr/bin/python3"
    assert os.readlink(workspace.root / "up") == "../../x"
    assert (workspace.root / "mark").read_text() == "inside"


def _laid_alone(kind: bytes) -> str:
    return "mine" if kind == _FILE else ""


@pytest.mark.parametrize("kind", [_FILE, _FIFO], ids=["file", "fifo"])
@pytest.mark.parametrize("name", ["./out", "rootlink", "mark"], ids=["out-of-it", "to-a-directory", "to-the-marker"])
async def test_a_member_that_is_no_directory_takes_the_place_of_the_workspace_s_link_at_its_name(
    workspace: _Workspace, name: str, kind: bytes
) -> None:
    await workspace.check((name, kind, _laid_alone(kind)))


@pytest.mark.parametrize("kind", [_FILE, _FIFO], ids=["file", "fifo"])
@pytest.mark.parametrize("target", ["../x", SESSION_MARKER_NAME], ids=["out-of-it", "to-the-marker"])
async def test_a_member_that_is_no_directory_at_the_tar_s_link_is_judged_at_its_own_name(
    workspace: _Workspace, target: str, kind: bytes
) -> None:
    await workspace.check(("l", _SYM, target), ("l", kind, _laid_alone(kind)))


@pytest.mark.parametrize(
    "name", ["x/..", "x/../", "..", "x/.", "x/./", ".", "./", "sub/x/y/../.."], ids=lambda name: repr(name)
)
async def test_a_symbolic_link_with_no_name_of_its_own_is_refused(workspace: _Workspace, name: str) -> None:
    (workspace.root / "d").mkdir()
    (workspace.root / "sub/x/y").mkdir(parents=True)
    (workspace.root / "sub/x/y/l").symlink_to("..")
    with pytest.raises(SandboxRefusedError) as refused:
        await workspace.put(_tar(_FIRST, (name, _SYM, "sub/x/y/l"), ("after.txt", _FILE, "after")), at="d")
    assert str(refused.value) == f"tar member {name} is a link with no name of its own, which no unpack lays"
    assert not (workspace.root / "d/first.txt").exists()


_A_STANDING_DIRECTORY = [
    pytest.param([], "sub", id="the-workspace-s"),
    pytest.param([("d", _DIR, "")], "d", id="one-the-tar-makes"),
    pytest.param([("new/deep", _FILE, "x")], "new", id="one-the-tar-makes-on-the-way-to-a-deeper-member"),
]


@pytest.mark.parametrize(("made", "name"), _A_STANDING_DIRECTORY)
@pytest.mark.parametrize("target", [".", "/etc", "../beside"], ids=["itself", "absolute", "outside"])
async def test_a_symbolic_link_named_where_a_directory_stands_is_refused_before_anything_is_unpacked(
    workspace: _Workspace, made: list[_Entry], name: str, target: str
) -> None:
    with pytest.raises(SandboxRefusedError) as refused:
        await workspace.put(_tar(_FIRST, *made, (name, _SYM, target), (f"{name}/x", _FILE, "x")))
    assert str(refused.value) == (
        f"tar member {name} is a link named where a directory stands, which a directory put does not lay"
    )
    assert not (workspace.root / "first.txt").exists()
    assert (workspace.root / "sub").is_dir()


async def test_a_member_through_a_link_under_a_directory_a_symbolic_link_is_named_at_lands_nowhere(
    workspace: _Workspace,
) -> None:
    (workspace.root / "sub/held").symlink_to("../../beside")
    with pytest.raises(SandboxRefusedError):
        await workspace.put(_tar(("sub", _SYM, "."), ("sub/held/x", _FILE, "x")))
    assert os.listdir(workspace.beside) == ["secret"]


async def test_a_symbolic_link_named_where_a_link_to_a_directory_stands_lands_in_its_place(
    workspace: _Workspace,
) -> None:
    await workspace.put(_tar(("rootlink", _SYM, "/etc")))
    assert os.readlink(workspace.root / "rootlink") == "/etc"
    assert (workspace.root / "sub").is_dir()


@pytest.mark.parametrize(
    ("entries", "written"),
    [
        pytest.param(
            [("x/..", _SYM, "sub/x/y"), ("../../escaped.txt", _FILE, "outside")], "../escaped.txt", id="outside"
        ),
        pytest.param([("x/..", _SYM, "sub/x"), (f"../{SESSION_MARKER_NAME}", _FILE, "forged")], None, id="the-marker"),
    ],
)
async def test_a_member_after_a_link_named_by_its_parent_lands_nowhere(
    workspace: _Workspace, entries: list[_Entry], written: str | None
) -> None:
    (workspace.root / "d").mkdir()
    (workspace.root / "sub/x/y").mkdir(parents=True)
    with pytest.raises(SandboxRefusedError):
        await workspace.put(_tar(*entries), at="d")
    assert (workspace.root / SESSION_MARKER_NAME).read_text() == "platform"
    if written is not None:
        assert not (workspace.root / written).exists()


@pytest.mark.parametrize(
    ("kind", "named"),
    [
        (tarfile.CHRTYPE, "a character device"),
        (tarfile.BLKTYPE, "a block device"),
        (tarfile.LNKTYPE, "a hard link"),
        (tarfile.CONTTYPE, "of type b'7'"),
    ],
)
async def test_a_member_of_a_type_a_directory_put_does_not_carry_is_refused(
    workspace: _Workspace, kind: bytes, named: str
) -> None:
    with pytest.raises(SandboxRefusedError) as refused:
        await workspace.check(_FIRST, ("dev", kind, ""))
    assert str(refused.value) == f"tar member dev is {named}, which a directory put does not carry"
    assert workspace.asked == [str(workspace.root / "first.txt")]


_HARD_LINKS = [
    pytest.param([("./a/f", _FILE, "f"), ("./h", _HARD, "./a/f")], id="to-an-earlier-member"),
    pytest.param([("h", _HARD, "inside.txt")], id="to-the-workspace-s-file"),
    pytest.param([("h", _HARD, "../beside/secret")], id="to-a-file-outside"),
    pytest.param([("h", _HARD, "/etc/passwd")], id="to-an-absolute-path-outside"),
    pytest.param([("h", _HARD, "out/secret")], id="through-the-workspace-s-link"),
    pytest.param([("out", _HARD, "inside.txt")], id="at-the-workspace-s-link"),
    pytest.param([("../..", _HARD, "inside.txt")], id="named-by-a-parent-s-parent"),
    pytest.param([("h", _HARD, SESSION_MARKER_NAME)], id="to-the-marker"),
    pytest.param([("h", _HARD, f"rootlink/{SESSION_MARKER_NAME}")], id="to-the-marker-through-a-link"),
    pytest.param([("h", _HARD, "sub")], id="to-a-directory"),
    pytest.param([("h", _HARD, "missing")], id="to-nothing"),
    pytest.param(
        [
            ("a", _DIR, ""),
            ("b", _DIR, ""),
            ("b/f", _FILE, "f"),
            ("x", _SYM, "a"),
            ("x/f", _SYM, ".."),
            ("x", _SYM, "b"),
            ("h", _FILE, "h"),
            ("h", _HARD, "x/f"),
            ("h/escaped.txt", _FILE, "outside"),
        ],
        id="over-a-file-to-a-member-a-later-link-moves-away",
    ),
]


@pytest.mark.parametrize("entries", _HARD_LINKS)
async def test_a_hard_link_is_refused_whatever_it_links_to(workspace: _Workspace, entries: list[_Entry]) -> None:
    with pytest.raises(SandboxRefusedError) as refused:
        await workspace.put(_tar(_FIRST, *entries))
    assert type(refused.value) is SandboxRefusedError
    hard_link = next(entry for entry in entries if entry[1] == _HARD)
    assert str(refused.value) == f"tar member {hard_link[0]} is a hard link, which a directory put does not carry"
    assert not (workspace.root / "first.txt").exists()
    assert not (workspace.root.parent / "escaped.txt").exists()
    assert (workspace.root / SESSION_MARKER_NAME).read_text() == "platform"


_ON_A_DIRECTORY = [
    pytest.param([], "sub", id="the-workspace-s-directory"),
    pytest.param([], ".", id="the-put-s-own-directory"),
    pytest.param([("d", _DIR, "")], "d", id="a-directory-the-tar-makes"),
]


@pytest.mark.parametrize("kind", [_FILE, _FIFO], ids=["file", "fifo"])
@pytest.mark.parametrize(("made", "name"), _ON_A_DIRECTORY)
@pytest.mark.parametrize("link_first", [False, True], ids=["link-laid-after", "link-laid-before"])
async def test_a_member_landing_on_a_directory_leaves_it_a_directory_for_the_members_after_it(
    workspace: _Workspace, made: list[_Entry], name: str, kind: bytes, link_first: bool
) -> None:
    value = "x" if kind == _FILE else ""
    member, link = (name, kind, value), (f"{name}/l", _SYM, "/etc")
    laid = (link, member) if link_first else (member, link)
    with pytest.raises(SandboxTarMemberOutsideWorkspaceError) as refused:
        await workspace.check(*made, *laid, (f"{name}/l/x", _FILE, "x"))
    assert str(refused.value) == f"tar member {name}/l/x leaves the workspace"


@pytest.mark.parametrize("kind", [_FILE, _FIFO], ids=["file", "fifo"])
@pytest.mark.parametrize("name", ["sub", "."])
async def test_a_member_landing_on_a_directory_leaves_the_workspace_s_links_under_it_for_the_members_after_it(
    workspace: _Workspace, name: str, kind: bytes
) -> None:
    (workspace.root / name / "held").symlink_to("/etc")
    with pytest.raises(SandboxTarMemberOutsideWorkspaceError) as refused:
        await workspace.check((name, kind, "x" if kind == _FILE else ""), (f"{name}/held/x", _FILE, "x"))
    assert str(refused.value) == f"tar member {name}/held/x leaves the workspace"


async def test_a_loop_of_the_tar_s_links_is_refused(workspace: _Workspace) -> None:
    with pytest.raises(SandboxRefusedError, match="follows too many symbolic links"):
        await workspace.check(("a", _SYM, "b"), ("b", _SYM, "a"), ("a/x", _FILE, "x"))


def _tree(root: Path) -> dict[str, tuple[int, str]]:
    """What stands under ``root``: each entry's mode, and its content or its link's target."""
    found: dict[str, tuple[int, str]] = {}
    for path in root.rglob("*"):
        mode = path.lstat().st_mode
        held = os.readlink(path) if path.is_symlink() else path.read_text() if path.is_file() else ""
        found[str(path.relative_to(root))] = (mode, held)
    return found


async def test_a_directory_got_as_a_tar_and_put_back_lands_as_it_was(tmp_path: Path) -> None:
    source = tmp_path / "source"
    (source / "d").mkdir(parents=True)
    (source / "d/shared").write_text("shared")
    (source / "d/shared").chmod(0o664)
    (source / "tool").write_text("tool")
    (source / "tool").chmod(0o4755)
    (source / "venv-python").symlink_to("/usr/bin/python3")
    os.mkfifo(source / "fifo", 0o640)
    stream = subprocess.run(
        ["tar", "-c", "-C", str(source), "."], capture_output=True, check=True, timeout=WAIT_TIMEOUT_S
    ).stdout
    target = Path(os.path.realpath(tmp_path)) / "target"
    target.mkdir()
    await check_tar_members(tar_members(stream), path=str(target), root=str(target), stat=_host_stat)
    _unpack(stream, str(target))
    assert _tree(target) == _tree(source)


async def _host_stat(path: str) -> PathEntry | None:
    return stat_host_path(path)


async def test_the_runtime_is_asked_once_a_path_and_never_under_a_directory_the_tar_makes(
    workspace: _Workspace,
) -> None:
    await workspace.check(
        ("new", _DIR, ""),
        ("new/l", _SYM, "a"),
        ("new/a", _FILE, "a"),
        ("new/b", _FILE, "b"),
        ("sub/a", _FILE, "a"),
        ("sub/b", _FILE, "b"),
    )
    root = workspace.root
    assert workspace.asked == [str(root / "new"), str(root / "sub"), str(root / "sub/a"), str(root / "sub/b")]


@pytest.mark.parametrize("error", [SandboxError("the engine failed"), asyncio.CancelledError()])
async def test_a_runtime_s_failure_is_the_check_s(workspace: _Workspace, error: BaseException) -> None:
    async def failing(path: str) -> PathEntry | None:
        raise error

    with pytest.raises(type(error)) as failed:
        await check_tar_members(
            tar_members(_tar(_FIRST)), path=str(workspace.root), root=str(workspace.root), stat=failing
        )
    assert failed.value is error


async def test_other_work_runs_while_a_tar_of_many_members_is_read(workspace: _Workspace) -> None:
    stream = _tar(*((f"f{number}", _FILE, "") for number in range(50)))
    turns = 0

    async def other_work() -> None:
        nonlocal turns
        while True:
            turns += 1
            await asyncio.sleep(0)

    other = asyncio.create_task(other_work())
    try:
        await workspace.put(stream, at="sub")
        assert turns >= 50
        turns = 0
        assert (await _filtered(stream, set(), size=len(stream)))[0] == stream
        assert turns >= 50
    finally:
        other.cancel()


# -- A stream passed on without some members -----------------------------------


async def _chunks(stream: bytes, size: int) -> AsyncIterator[bytes]:
    for start in range(0, len(stream), size):
        yield stream[start : start + size]


async def _filtered(stream: bytes, names: set[str], *, size: int = 700) -> tuple[bytes, list[tarfile.TarInfo]]:
    passed, taken = filter_tar_members(_chunks(stream, size), lambda member: member.name in names)
    return b"".join([piece async for piece in passed]), taken


def _contents(stream: bytes) -> dict[str, tuple[bytes, str, bytes]]:
    with tarfile.open(fileobj=io.BytesIO(stream), mode="r:") as archive:
        return {
            member.name: (
                member.type,
                member.linkname,
                archive.extractfile(member).read() if member.isreg() else b"",  # type: ignore[union-attr]
            )
            for member in archive.getmembers()
        }


_LONG = "long/" + "n" * 150
_ENTRIES: list[_Entry] = [
    ("d", _DIR, ""),
    ("d/empty", _FILE, ""),
    ("d/block", _FILE, "b" * 512),
    ("taken", _FILE, "t" * 1300),
    (_LONG, _FILE, "long"),
    ("link", _SYM, "../" + "t" * 150),
    ("fifo", _FIFO, ""),
    ("ü", _FILE, "u"),
]


@pytest.mark.parametrize("size", [1, 511, 512, 4096, 1_000_000])
@pytest.mark.parametrize("tar_format", [tarfile.GNU_FORMAT, tarfile.PAX_FORMAT], ids=["gnu", "pax"])
async def test_the_members_taken_leave_the_stream_and_the_rest_pass_as_they_came(tar_format: int, size: int) -> None:
    stream = _tar(*_ENTRIES, tar_format=tar_format)
    whole, none_taken = await _filtered(stream, set(), size=size)
    assert (whole, none_taken) == (stream, [])
    passed, taken = await _filtered(stream, {"taken", _LONG, "link"}, size=size)
    assert [(member.name, member.size, member.linkname) for member in taken] == [
        ("taken", 1300, ""),
        (_LONG, 4, ""),
        ("link", 0, "../" + "t" * 150),
    ]
    assert _contents(passed) == {
        name: held for name, held in _contents(stream).items() if name not in {"taken", _LONG, "link"}
    }


async def test_a_header_for_every_member_stays_where_the_member_after_it_is_taken() -> None:
    stream = io.BytesIO()
    with tarfile.open(
        fileobj=stream, mode="w", format=tarfile.PAX_FORMAT, pax_headers={"uname": "everyone"}
    ) as archive:
        archive.addfile(tarfile.TarInfo("taken"))
        archive.addfile(tarfile.TarInfo("kept"))
    passed, taken = await _filtered(stream.getvalue(), {"taken"})
    assert [member.uname for member in taken] == ["everyone"]
    with tarfile.open(fileobj=io.BytesIO(passed), mode="r:") as archive:
        assert [(member.name, member.uname) for member in archive.getmembers()] == [("kept", "everyone")]


@pytest.mark.parametrize("tar_format", ["gnu", "posix"])
async def test_a_sparse_file_is_passed_or_taken_whole(tmp_path: Path, tar_format: str) -> None:
    with (tmp_path / "sparse").open("wb") as sparse:
        for position in range(0, 60 * 65536, 65536):
            sparse.seek(position)
            sparse.write(b"data" * 1024)
    (tmp_path / "zlast").write_text("last")
    stream = subprocess.run(
        ["tar", "-c", "-S", f"--format={tar_format}", "-C", str(tmp_path), "sparse", "zlast"],
        capture_output=True,
        check=True,
        timeout=WAIT_TIMEOUT_S,
    ).stdout
    assert tar_members(stream)[0].issparse()
    assert (await _filtered(stream, {"zlast"}))[0] != stream
    assert (await _filtered(stream, set()))[0] == stream
    passed, taken = await _filtered(stream, {"sparse"})
    assert [(member.name, member.size) for member in taken] == [("sparse", 59 * 65536 + 4096)]
    assert _contents(passed) == {"zlast": (tarfile.REGTYPE, "", b"last")}


async def test_a_member_s_data_passes_before_the_stream_has_given_the_whole_of_it() -> None:
    gate = asyncio.Event()
    stream = _tar(("big", _FILE, "b" * 5000))

    async def slow() -> AsyncIterator[bytes]:
        yield stream[:1024]
        await park_until(gate)
        yield stream[1024:]

    passed, _ = filter_tar_members(slow(), lambda member: False)
    assert await anext(passed) + await anext(passed) == stream[:1024]
    gate.set()
    assert stream[:1024] + b"".join([piece async for piece in passed]) == stream


@pytest.mark.parametrize(
    "stream",
    [
        pytest.param(b"", id="empty"),
        pytest.param(b"no tar" * 200, id="no-tar"),
        pytest.param(_tar(_FIRST)[:100], id="cut-in-a-header"),
        pytest.param(_tar(_FIRST)[:600], id="cut-in-a-file"),
        pytest.param(_tar((_LONG, _FILE, ""))[:1024], id="cut-before-the-header-a-long-name-is-for"),
        pytest.param(_tar(_FIRST)[:1024] + b"x" * 512, id="a-second-header-that-is-none"),
        pytest.param(_tar((_LONG, _FILE, ""))[:1024] + bytes(1024), id="a-long-name-for-no-member"),
    ],
)
async def test_a_stream_that_is_no_whole_tar_raises(stream: bytes) -> None:
    with pytest.raises(SandboxError, match=r"^the directory transfer is not a tar stream: ") as failed:
        await _filtered(stream, set())
    assert type(failed.value) is SandboxError


async def test_a_stream_ending_at_a_member_s_end_is_whole() -> None:
    stream = _tar(_FIRST)[:1024]
    assert (await _filtered(stream, set()))[0] == stream


@pytest.mark.parametrize("error", [RuntimeError("the transport failed"), asyncio.CancelledError()])
async def test_the_source_s_failure_is_the_passed_on_stream_s(error: BaseException) -> None:
    async def failing() -> AsyncIterator[bytes]:
        yield _tar(_FIRST)[:700]
        raise error

    passed, _ = filter_tar_members(failing(), lambda member: False)
    with pytest.raises(type(error)) as failed:
        async for _ in passed:
            pass
    assert failed.value is error


async def test_the_predicate_s_failure_is_the_passed_on_stream_s() -> None:
    error = ValueError("the predicate failed")

    def failing(member: tarfile.TarInfo) -> bool:
        raise error

    passed, taken = filter_tar_members(_chunks(_tar(_FIRST), 700), failing)
    with pytest.raises(ValueError, match=r"^the predicate failed$") as failed:
        await anext(passed)
    assert failed.value is error
    assert taken == []
