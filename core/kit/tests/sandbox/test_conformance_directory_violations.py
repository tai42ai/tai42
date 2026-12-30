"""The directory checks have teeth: each FAILS loudly against a provider that breaks exactly the
directory property it certifies.

These drive the kit's directory checks against deliberately
non-conformant fakes: one that lists nothing, lists a link to a directory as a directory or miscounts a
file's bytes, answers a listing of nothing or of a file otherwise than refused by its class; one whose
directory get carries nothing, loses the modes or a hard link or names its members otherwise than from
inside, whose put back loses a fifo, whose put over the standing directory fails at its fifo, or that
cannot make a fifo; one that takes a tar member landing outside the workspace, a device, a hard link to no
member before it or a symbolic link named where a directory stands, refuses it by another
class or text, or leaves the member before it; and one that offers a verb its config names refused.
"""

from __future__ import annotations

import dataclasses
import errno
import io
import os
import tarfile
from collections.abc import Awaitable, Callable
from typing import ClassVar, cast

import pytest
from tai42_contract.sandbox import (
    ExecResult,
    SandboxDirEntry,
    SandboxError,
    SandboxFileNotFoundError,
    SandboxRefusedError,
    SandboxTarMemberOutsideWorkspaceError,
)

from tai42_kit.sandbox import KitSandboxSession, ManagedSandbox, SandboxConformanceConfig
from tai42_kit.sandbox.conformance_directories import (
    check_directory_put_containment,
    check_directory_transfer,
    check_list_dir,
)
from tai42_kit.sandbox.conformance_harness import REFUSABLE_VERBS, with_permissive_policy
from tai42_kit.sandbox.session import PathEntry
from tai42_kit.sandbox.tar_stream import tar_members

from .fakes import (
    FAKE_CONFORMANCE_CONFIG,
    CommandFailingSandbox,
    EmptyDirectorySandbox,
    EmptyListingSandbox,
    FakeSandbox,
    FakeSandboxSession,
    VerbLackingSandbox,
    permissive_sandbox_handing,
    permissive_sandbox_of,
)

_REFUSING_CONFIG = dataclasses.replace(FAKE_CONFORMANCE_CONFIG, refused_verbs=REFUSABLE_VERBS)

_Check = Callable[[ManagedSandbox, SandboxConformanceConfig], Awaitable[None]]

_CHECKS: tuple[_Check, ...] = (check_list_dir, check_directory_transfer, check_directory_put_containment)


@pytest.mark.parametrize("check", _CHECKS)
async def test_the_fake_passes_the_check(check: _Check) -> None:
    await check(with_permissive_policy(FakeSandbox()), FAKE_CONFORMANCE_CONFIG)


@pytest.mark.parametrize("check", _CHECKS)
async def test_a_provider_that_lacks_the_verbs_named_refused_passes_on_their_refusal(check: _Check) -> None:
    await check(with_permissive_policy(VerbLackingSandbox()), _REFUSING_CONFIG)


@pytest.mark.parametrize("check", _CHECKS)
async def test_a_verb_named_refused_that_the_provider_offers_is_caught(check: _Check) -> None:
    with pytest.raises(AssertionError, match=r"is named refused for the provider but was not refused$"):
        await check(with_permissive_policy(FakeSandbox()), _REFUSING_CONFIG)


# -- the listing --------------------------------------------------------------------------------


class _LinkListedAsADirectorySession(FakeSandboxSession):
    async def _list_dir(self, path: str) -> list[SandboxDirEntry]:
        entries = await super()._list_dir(path)
        # A link to a directory reported by its target's kind.
        return [entry.model_copy(update={"kind": "dir"}) if entry.name == "link" else entry for entry in entries]


class _BytesMiscountedSession(FakeSandboxSession):
    async def _list_dir(self, path: str) -> list[SandboxDirEntry]:
        return [entry.model_copy(update={"bytes": 0}) for entry in await super()._list_dir(path)]


async def test_a_listing_that_hides_the_entries_is_caught() -> None:
    with pytest.raises(AssertionError, match=r"^list_dir reported the directory's entries as \{\}, not "):
        await check_list_dir(with_permissive_policy(EmptyListingSandbox()), FAKE_CONFORMANCE_CONFIG)


async def test_a_link_to_a_directory_listed_as_a_directory_is_caught() -> None:
    with pytest.raises(AssertionError, match=r"as \{'a\.txt': 'file', 'link': 'dir', 'sub': 'dir'\}, not "):
        await check_list_dir(permissive_sandbox_of(_LinkListedAsADirectorySession), FAKE_CONFORMANCE_CONFIG)


async def test_a_listing_that_miscounts_a_file_s_bytes_is_caught() -> None:
    with pytest.raises(AssertionError, match=r"^list_dir reported a file of 3 bytes as 0$"):
        await check_list_dir(permissive_sandbox_of(_BytesMiscountedSession), FAKE_CONFORMANCE_CONFIG)


class _NothingListedSession(KitSandboxSession):
    async def list_dir(self, path: str) -> list[SandboxDirEntry]:
        if path == "absent":
            return []  # a listing of nothing answered as an empty directory
        return await super().list_dir(path)


class _FileListedAsAMissSession(KitSandboxSession):
    async def list_dir(self, path: str) -> list[SandboxDirEntry]:
        if path == "dir/a.txt":
            raise SandboxFileNotFoundError(path)  # a file answered as nothing there
        return await super().list_dir(path)


@pytest.mark.parametrize(
    ("handle_cls", "failure"),
    [
        (_NothingListedSession, r"^a listing of nothing was not refused$"),
        (
            _FileListedAsAMissSession,
            r"^a listing of a file was refused as a SandboxFileNotFoundError, not a SandboxNotADirectoryError$",
        ),
    ],
)
async def test_a_listing_of_no_directory_not_refused_by_its_class_is_caught(
    handle_cls: type[KitSandboxSession], failure: str
) -> None:
    with pytest.raises(AssertionError, match=failure):
        await check_list_dir(permissive_sandbox_handing(handle_cls), FAKE_CONFORMANCE_CONFIG)


# -- the round trip -----------------------------------------------------------------------------


def _retarred(tar_stream: bytes, change: Callable[[tarfile.TarInfo], None]) -> bytes:
    """``tar_stream`` with each member's header changed by ``change``, a hard link's body the file it links."""
    out = io.BytesIO()
    with (
        tarfile.open(fileobj=io.BytesIO(tar_stream), mode="r:") as source,
        tarfile.open(fileobj=out, mode="w") as archive,
    ):
        for member in source.getmembers():
            body = source.extractfile(member) if member.isfile() or member.islnk() else None
            header = member.replace()
            change(header)
            archive.addfile(header, body)
    return out.getvalue()


class _SetGroupIdInheritedSession(FakeSandboxSession):
    """A workspace whose directories are made with the set-group-id bit, which a numeric mode leaves on them."""

    def _run_tree_command(self, cmd: list[str]) -> ExecResult | None:
        path = self._resolve(cmd[-1])
        held = self._members.get(path)
        result = super()._run_tree_command(cmd)
        made = self._members.get(path)
        if cmd[0] in ("chmod", "mkdir") and cmd[1] != "g-s" and made is not None and made.isdir():
            made.mode |= 0o2000 if held is None else held.mode & 0o2000
        return result


async def test_a_workspace_whose_directories_inherit_the_set_group_id_bit_passes() -> None:
    await check_directory_transfer(permissive_sandbox_of(_SetGroupIdInheritedSession), FAKE_CONFORMANCE_CONFIG)


class _ModesLostSession(FakeSandboxSession):
    async def _get_directory(self, path: str) -> bytes:
        def plain(member: tarfile.TarInfo) -> None:
            member.mode = 0o644

        return _retarred(await super()._get_directory(path), plain)


class _NamedFromOutsideSession(FakeSandboxSession):
    async def _get_directory(self, path: str) -> bytes:
        def outside(member: tarfile.TarInfo) -> None:
            member.name = f"tree/{member.name.removeprefix('./')}"
            if member.islnk():
                member.linkname = f"tree/{member.linkname.removeprefix('./')}"

        return _retarred(await super()._get_directory(path), outside)


class _HardLinkLostOnGetSession(FakeSandboxSession):
    async def _get_directory(self, path: str) -> bytes:
        stream = await super()._get_directory(path)
        with tarfile.open(fileobj=io.BytesIO(stream), mode="r:") as archive:
            files = {member.name: member for member in archive.getmembers() if member.isfile()}

        def apart(member: tarfile.TarInfo) -> None:
            if member.islnk():
                # The second name carried as a file of its own, with the first name's mode and bytes.
                target = files[member.linkname]
                member.type, member.linkname, member.size, member.mode = tarfile.REGTYPE, "", target.size, target.mode

        return _retarred(stream, apart)


class _FifoLostOnPutSession(FakeSandboxSession):
    async def _put_directory(self, path: str, tar_stream: bytes, *, existing_directory: str) -> None:
        await super()._put_directory(path, tar_stream, existing_directory=existing_directory)
        for name in [name for name, member in self._members.items() if member.isfifo()]:
            del self._members[name]  # a fifo that never landed


@pytest.mark.parametrize(
    ("session_cls", "failure"),
    [
        (_ModesLostSession, r"^a directory get does not carry the directory as it was: \. as "),
        (_NamedFromOutsideSession, r"^a directory get does not carry the directory as it was: \. as None"),
        (_HardLinkLostOnGetSession, r"^a directory get does not carry the directory as it was: \./note\.txt as "),
        (
            _FifoLostOnPutSession,
            r"^a directory got and put back at its path does not carry the directory as it was: \./pipe as None",
        ),
    ],
)
async def test_a_directory_that_does_not_move_as_it_was_is_caught(
    session_cls: type[FakeSandboxSession], failure: str
) -> None:
    with pytest.raises(AssertionError, match=failure):
        await check_directory_transfer(permissive_sandbox_of(session_cls), FAKE_CONFORMANCE_CONFIG)


class _StandingFifoFailingSession(FakeSandboxSession):
    async def _put_directory(self, path: str, tar_stream: bytes, *, existing_directory: str) -> None:
        with tarfile.open(fileobj=io.BytesIO(tar_stream), mode="r:") as archive:
            for member in archive.getmembers():
                landing = await self._landing(path, member.name)
                if member.isfifo() and landing in self._members:
                    # A fifo member laid where a fifo stands, nothing removed first.
                    raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST))
        await super()._put_directory(path, tar_stream, existing_directory=existing_directory)


async def test_a_directory_put_over_itself_that_fails_at_a_standing_fifo_is_caught() -> None:
    with pytest.raises(SandboxError, match=r"^\[Errno 17\] File exists$"):
        await check_directory_transfer(permissive_sandbox_of(_StandingFifoFailingSession), FAKE_CONFORMANCE_CONFIG)


async def test_a_directory_get_that_carries_nothing_is_caught() -> None:
    with pytest.raises(AssertionError, match=r"^a directory get does not carry the directory as it was: "):
        await check_directory_transfer(with_permissive_policy(EmptyDirectorySandbox()), FAKE_CONFORMANCE_CONFIG)


async def test_a_directory_that_cannot_be_made_is_caught() -> None:
    with pytest.raises(AssertionError, match=r"^mkfifo -m 640 tree/pipe exited 1: mkfifo: failed$"):
        await check_directory_transfer(with_permissive_policy(CommandFailingSandbox("mkfifo")), FAKE_CONFORMANCE_CONFIG)


# -- containment --------------------------------------------------------------------------------


class _MemberTakenSession(KitSandboxSession):
    """A handle whose directory put of a tar holding ``taken`` lands it without a refusal."""

    taken: ClassVar[str]

    async def put_file(self, path: str, data: bytes, *, directory: bool = False) -> None:
        if directory and any(member.name == self.taken for member in tar_members(data)):
            return
        await super().put_file(path, data, directory=directory)


@pytest.mark.parametrize(
    ("taken", "what"),
    [
        ("../../conf-escape.txt", "a member landing outside by its name"),
        ("/conf-escape.txt", "a member landing outside by an absolute name"),
        ("../outside/conf-escape.txt", "a member landing outside through the workspace's link"),
        ("out/conf-escape.txt", "a member landing outside through the tar's link"),
        ("device", "a device"),
        ("same", "a hard link to no member before it"),
        ("sub/conf-escape.txt", "a symbolic link named where a directory stands"),
    ],
)
async def test_a_directory_put_that_takes_a_member_it_must_refuse_is_caught(
    taken: str, what: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_MemberTakenSession, "taken", taken, raising=False)
    with pytest.raises(AssertionError, match=rf"^a directory put with {what} was not refused$"):
        await check_directory_put_containment(permissive_sandbox_handing(_MemberTakenSession), FAKE_CONFORMANCE_CONFIG)


class _WorkspaceLinkAnsweredInsideSession(FakeSandboxSession):
    async def _stat(self, path: str) -> PathEntry | None:
        entry = await super()._stat(path)
        if entry is not None and entry.link_target == "/":
            return PathEntry("symlink", self.workspace_path)  # the link out answered as a link to the workspace
        return entry


async def test_a_link_out_of_the_workspace_answered_as_inside_is_caught() -> None:
    with pytest.raises(
        AssertionError, match=r"^a directory put with a member landing outside through the workspace's link was not"
    ):
        await check_directory_put_containment(
            permissive_sandbox_of(_WorkspaceLinkAnsweredInsideSession), FAKE_CONFORMANCE_CONFIG
        )


class _OtherRefusalSession(KitSandboxSession):
    """A handle whose refusal of an escaping member is ``refusal``."""

    refusal: ClassVar[SandboxRefusedError]

    async def put_file(self, path: str, data: bytes, *, directory: bool = False) -> None:
        try:
            await super().put_file(path, data, directory=directory)
        except SandboxTarMemberOutsideWorkspaceError as refused:
            raise self.refusal from refused


@pytest.mark.parametrize(
    ("refusal", "failure"),
    [
        (
            SandboxRefusedError("refused"),
            r"by its name was refused as a SandboxRefusedError, not a SandboxTarMemberOutsideWorkspaceError$",
        ),
        (
            SandboxTarMemberOutsideWorkspaceError("elsewhere"),
            r"by its name does not carry the contract's text: tar member elsewhere leaves the workspace$",
        ),
    ],
)
async def test_an_escaping_member_refused_by_another_class_or_text_is_caught(
    refusal: SandboxRefusedError, failure: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_OtherRefusalSession, "refusal", refusal, raising=False)
    with pytest.raises(AssertionError, match=failure):
        await check_directory_put_containment(permissive_sandbox_handing(_OtherRefusalSession), FAKE_CONFORMANCE_CONFIG)


class _FirstMemberLeftSession(KitSandboxSession):
    """A handle whose refused directory put has landed the member before the refused one."""

    async def put_file(self, path: str, data: bytes, *, directory: bool = False) -> None:
        try:
            await super().put_file(path, data, directory=directory)
        except SandboxRefusedError:
            if directory:
                [runtime] = cast(FakeSandbox, self._sandbox).sessions.values()
                runtime._files[f"{self.workspace_path}/{path}/first.txt"] = b"first"
            raise


async def test_a_refused_directory_put_that_left_its_first_member_is_caught() -> None:
    with pytest.raises(AssertionError, match=r"by its name was refused and left its first member$"):
        await check_directory_put_containment(
            permissive_sandbox_handing(_FirstMemberLeftSession), FAKE_CONFORMANCE_CONFIG
        )
