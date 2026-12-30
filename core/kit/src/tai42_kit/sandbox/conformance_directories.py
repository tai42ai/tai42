"""The directory checks of the sandbox conformance suite: ``list_dir`` and the directory form of a transfer.

A listing names each entry of a workspace directory with its kind. A directory moves as one form of tar, its members
named from inside it, and lands as it was: every kind, mode, link and byte; a get carries a second name of a file as
a hard link, which a put lands as a copy of the file. A put whose tar holds a member landing outside the workspace, of a
kind a put does not carry, or a hard link to no member before it, writes nothing. A verb the config names refused is
asserted refused in its check's place.
"""

from __future__ import annotations

import io
import tarfile
from dataclasses import dataclass, replace

from tai42_contract.sandbox import (
    SandboxFileNotFoundError,
    SandboxNotADirectoryError,
    SandboxRefusedError,
    SandboxSession,
    SandboxTarMemberOutsideWorkspaceError,
)

from tai42_kit.sandbox.base import ManagedSandbox
from tai42_kit.sandbox.conformance_harness import (
    EMPTY_TAR,
    SandboxConformanceConfig,
    conformance_spec,
    expect_refusal,
    expect_refused,
    make_symbolic_link,
    tar_of,
)


async def check_list_dir(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """``list_dir`` names every entry: a directory as ``dir``, any other as ``file``, a link to a directory too.

    A listing where nothing is is a miss, and one of a file is refused.
    """
    session = await sandbox.create_session(conformance_spec(config, workspace_key="conf-list"))
    try:
        await session.put_file("dir/a.txt", b"abc")
        if "list_dir" in config.refused_verbs:
            await expect_refused(sandbox, "list_dir", session.list_dir("dir"))
            return
        await session.put_file("dir/sub/b.txt", b"b")
        await make_symbolic_link(session, "sub", "dir/link")
        entries = {entry.name: entry for entry in await session.list_dir("dir")}
        kinds = {name: entries[name].kind for name in sorted(entries)}
        expected = {"a.txt": "file", "link": "file", "sub": "dir"}
        if kinds != expected:
            raise AssertionError(f"list_dir reported the directory's entries as {kinds}, not {expected}")
        if entries["a.txt"].bytes != 3:
            raise AssertionError(f"list_dir reported a file of 3 bytes as {entries['a.txt'].bytes}")
        await expect_refusal(session.list_dir("absent"), "a listing of nothing", refusal=SandboxFileNotFoundError)
        await expect_refusal(session.list_dir("dir/a.txt"), "a listing of a file", refusal=SandboxNotADirectoryError)
    finally:
        await session.destroy()


@dataclass(frozen=True)
class _Member:
    """One member of a directory's tar: its kind and mode, a file's bytes or a link's target, and who shares its file.

    ``mode`` is ``None`` for a symbolic link, which has none of its own; ``shared_by`` names every member that is a
    hard link to one file, itself among them.
    """

    kind: str
    mode: int | None
    holds: bytes | str | None = None
    shared_by: frozenset[str] = frozenset()


# The directory the transfer case moves: its files, then the commands that make the rest of it in the workspace.
_TREE = "tree"
_TREE_FILES = {"note.txt": b"note", "run": b"run", "sub/.inner": b"inner"}
_TREE_COMMANDS = (
    ("chmod", "664", f"{_TREE}/note.txt"),
    ("chmod", "4755", f"{_TREE}/run"),
    ("chmod", "600", f"{_TREE}/sub/.inner"),
    ("chmod", "755", f"{_TREE}/sub"),
    ("ln", f"{_TREE}/note.txt", f"{_TREE}/same-note"),
    ("ln", "-s", "/etc/passwd", f"{_TREE}/outside"),
    ("mkfifo", "-m", "640", f"{_TREE}/pipe"),
    ("mkdir", "-m", "750", f"{_TREE}/empty"),
    # A directory made in one that carries the set-group-id bit inherits it, and a numeric mode leaves it there.
    ("chmod", "g-s", f"{_TREE}/empty"),
    ("chmod", "g-s", f"{_TREE}/sub"),
    ("chmod", "g-s", _TREE),
    ("chmod", "700", _TREE),
)
_NOTES = frozenset({"./note.txt", "./same-note"})
_TREE_MEMBERS = {
    ".": _Member("directory", 0o700),
    "./note.txt": _Member("file", 0o664, b"note", _NOTES),
    "./same-note": _Member("file", 0o664, b"note", _NOTES),
    "./run": _Member("file", 0o4755, b"run"),
    "./outside": _Member("symbolic link", None, "/etc/passwd"),
    "./pipe": _Member("fifo", 0o640),
    "./empty": _Member("directory", 0o750),
    "./sub": _Member("directory", 0o755),
    "./sub/.inner": _Member("file", 0o600, b"inner"),
}
# The directory put back: each name of the shared file a file of its own, as a put lands a hard link as a copy.
_TREE_PUT_BACK_MEMBERS = {name: replace(member, shared_by=frozenset()) for name, member in _TREE_MEMBERS.items()}


async def check_directory_transfer(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """A directory's get carries it whole, its members named from inside it; put back at its path, it lands as it was.

    The directory holds two names of one file, a symbolic link to a path outside the workspace, a fifo, an empty
    directory and a hidden file. The put back lands the two names as two files of the same bytes and mode, as a put
    lands a hard link as a copy of the file. The directory goes before it is put back, so what is read after is what
    the put wrote. Put once more over itself, each member taking the place of what stands at its name, it lands as it
    was again.
    """
    session = await sandbox.create_session(conformance_spec(config, workspace_key="conf-dir"))
    try:
        if "directory_transfer" in config.refused_verbs:
            await session.put_file("dir/a.txt", b"abc")
            await expect_refused(sandbox, "directory_transfer", session.get_file("dir", directory=True))
            await expect_refused(sandbox, "directory_transfer", session.put_file("copy", EMPTY_TAR, directory=True))
            return
        for name, data in _TREE_FILES.items():
            await session.put_file(f"{_TREE}/{name}", data)
        for argv in _TREE_COMMANDS:
            await _run_in_the_workspace(session, argv)
        got = await session.get_file(_TREE, directory=True)
        _expect_the_tree(got, _TREE_MEMBERS, "a directory get")
        await _run_in_the_workspace(session, ("rm", "-r", _TREE))
        for what in ("a directory got and put back at its path", "a directory got and put once more over itself"):
            await session.put_file(_TREE, got, directory=True)
            _expect_the_tree(await session.get_file(_TREE, directory=True), _TREE_PUT_BACK_MEMBERS, what)
    finally:
        await session.destroy()


async def _run_in_the_workspace(session: SandboxSession, argv: tuple[str, ...]) -> None:
    result = await session.exec(list(argv), timeout_seconds=30)
    if result.exit_code != 0:
        raise AssertionError(f"{' '.join(argv)} exited {result.exit_code}: {result.stderr.strip()}")


def _expect_the_tree(tar_stream: bytes, expected: dict[str, _Member], what: str) -> None:
    """Assert ``tar_stream``, which is ``what``, holds the ``expected`` members and nothing else."""
    found = _members_of(tar_stream)
    wrong = [
        f"{name} as {found.get(name)}, not {expected.get(name)}"
        for name in sorted(found.keys() | expected.keys())
        if found.get(name) != expected.get(name)
    ]
    if wrong:
        raise AssertionError(f"{what} does not carry the directory as it was: {'; '.join(wrong)}")


def _members_of(tar_stream: bytes) -> dict[str, _Member]:
    """Each member of ``tar_stream`` by its name, a hard link read as the file it links."""
    members: dict[str, _Member] = {}
    # Each file with more than one name: its first name in the tar, to every name.
    names_of: dict[str, set[str]] = {}
    with tarfile.open(fileobj=io.BytesIO(tar_stream), mode="r:") as archive:
        for member in archive.getmembers():
            if member.islnk():
                if member.linkname not in members:
                    raise AssertionError(f"the hard link {member.name} names no member before it: {member.linkname}")
                names_of.setdefault(member.linkname, {member.linkname}).add(member.name)
                members[member.name] = members[member.linkname]
            else:
                members[member.name] = _read_member(archive, member)
    for names in names_of.values():
        for name in names:
            members[name] = replace(members[name], shared_by=frozenset(names))
    return members


def _read_member(archive: tarfile.TarFile, member: tarfile.TarInfo) -> _Member:
    mode = member.mode & 0o7777
    if member.isdir():
        return _Member("directory", mode)
    if member.issym():
        return _Member("symbolic link", None, member.linkname)
    if member.isfifo():
        return _Member("fifo", mode)
    body = archive.extractfile(member)
    if body is None:
        return _Member(f"type {member.type!r}", mode)
    return _Member("file", mode, body.read())


# Tars whose last entry lands outside the workspace when put at ``into``: by its name, by an absolute name, through
# the workspace's link out, and through a link an earlier entry made.
_ESCAPING_TARS: dict[str, tuple[tuple[str, str, bytes | str], ...]] = {
    "by its name": (("file", "../../conf-escape.txt", b"escape"),),
    "by an absolute name": (("file", "/conf-escape.txt", b"escape"),),
    "through the workspace's link": (("file", "../outside/conf-escape.txt", b"escape"),),
    "through the tar's link": (("sym", "out", "/"), ("file", "out/conf-escape.txt", b"escape")),
}

# Tars whose last entry a put does not carry, each with its refusal's text.
_UNCARRIED_MEMBERS: dict[str, tuple[tuple[str, str, bytes | str | None], str]] = {
    "a device": (
        ("chr", "device", None),
        "tar member device is a character device, which a directory put does not carry",
    ),
    "a hard link to no member before it": (
        ("hard", "same", "held.txt"),
        "tar member same is a hard link to held.txt, which no file, link or fifo of the tar before it lays",
    ),
}


async def check_directory_put_containment(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """A directory put of a member landing outside, or of one a put does not carry, writes nothing.

    A put does not carry a device, a hard link to no member before it, or a link named where a directory stands.
    Each tar opens with a file ahead of its refused member, so a put that judges each member as it lands has
    written that file.
    """
    session = await sandbox.create_session(conformance_spec(config, workspace_key="conf-dir-contain"))
    try:
        if "directory_transfer" in config.refused_verbs:
            await expect_refused(sandbox, "directory_transfer", session.put_file("into", EMPTY_TAR, directory=True))
            return
        await session.put_file("into/held.txt", b"held")
        await session.put_file("into/sub/kept.txt", b"kept")
        await make_symbolic_link(session, "/", "outside")
        for shape, entries in _ESCAPING_TARS.items():
            await _expect_put_refused(
                session,
                entries,
                f"a directory put with a member landing outside {shape}",
                f"tar member {entries[-1][1]} leaves the workspace",
                refusal=SandboxTarMemberOutsideWorkspaceError,
            )
        for shape, (entry, text) in _UNCARRIED_MEMBERS.items():
            await _expect_put_refused(
                session,
                (entry,),
                f"a directory put with {shape}",
                text,
                refusal=SandboxRefusedError,
            )
        await _expect_put_refused(
            session,
            (("sym", "sub", "/"), ("file", "sub/conf-escape.txt", b"escape")),
            "a directory put with a symbolic link named where a directory stands",
            "tar member sub is a link named where a directory stands, which a directory put does not lay",
            refusal=SandboxRefusedError,
        )
    finally:
        await session.destroy()


async def _expect_put_refused(
    session: SandboxSession,
    entries: tuple[tuple[str, str, bytes | str | None], ...],
    what: str,
    text: str,
    *,
    refusal: type[SandboxRefusedError],
) -> None:
    """Assert the put at ``into`` of a file and then ``entries``, which is ``what``, is refused and left no file."""
    stream = tar_of(("file", "first.txt", b"first"), *entries)
    await expect_refusal(session.put_file("into", stream, directory=True), what, text, refusal=refusal)
    try:
        await session.get_file("into/first.txt")
    except SandboxFileNotFoundError:
        return
    raise AssertionError(f"{what} was refused and left its first member")
