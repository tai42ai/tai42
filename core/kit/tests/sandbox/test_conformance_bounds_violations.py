"""The workspace-bound checks have teeth: each FAILS loudly against a provider that breaks exactly the
clause it certifies.

These drive the containment and marker checks of :mod:`tai42_kit.sandbox.conformance_bounds` against
deliberately non-conformant fakes: one that serves a get through a symbolic link leaving the workspace,
lists or carries the marker through a link to the root, takes a tar entry landing at the marker, writes
the marker while refusing the entry, loses an entry landing beside it, loses a file on a directory get
put back, or lands a symbolic-link entry replacing the link to the marker elsewhere than it names.
"""

from __future__ import annotations

import io
import tarfile
from datetime import UTC, datetime

import pytest
from tai42_contract.sandbox import SESSION_MARKER_NAME, SandboxDirEntry, SandboxPlatformPathError

from tai42_kit.sandbox.conformance_bounds import check_file_path_containment, check_the_marker_is_the_platform_s

from .fakes import FAKE_CONFORMANCE_CONFIG, FakeSandbox, FakeSandboxSession, with_permissive_policy


def _members(tar_stream: bytes) -> list[tarfile.TarInfo]:
    with tarfile.open(fileobj=io.BytesIO(tar_stream)) as archive:
        return archive.getmembers()


def _sandbox_of(session_cls: type[FakeSandboxSession]) -> FakeSandbox:
    """A permissive fake provider whose sessions are ``session_cls``."""

    sandbox_cls = type(f"{session_cls.__name__}Sandbox", (FakeSandbox,), {"session_cls": session_cls})
    return with_permissive_policy(sandbox_cls())


class _LinkEscapingGetSession(FakeSandboxSession):
    async def get_file(self, path: str) -> bytes:
        if path.endswith("/outside/x"):
            return b""  # a get through a link leaving the workspace that should be refused
        return await super().get_file(path)


class _MarkerListedThroughALinkSession(FakeSandboxSession):
    async def list_dir(self, path: str) -> list[SandboxDirEntry]:
        entries = await super().list_dir(path)
        if path.endswith("/rootlink"):
            stamp = datetime(2020, 1, 1, tzinfo=UTC)
            # The root listed through a link with the marker among it.
            entries.append(SandboxDirEntry(name=SESSION_MARKER_NAME, kind="file", bytes=6, modified_at=stamp))
        return entries


class _MarkerCarriedThroughALinkSession(FakeSandboxSession):
    async def get_directory(self, path: str) -> bytes:
        got = await super().get_directory(path)
        if not path.endswith("/rootlink"):
            return got
        stream = io.BytesIO()
        with tarfile.open(fileobj=io.BytesIO(got)) as source, tarfile.open(fileobj=stream, mode="w") as archive:
            for member in source.getmembers():
                archive.addfile(member, source.extractfile(member))
            entry = tarfile.TarInfo(SESSION_MARKER_NAME)
            entry.size = 6
            archive.addfile(entry, io.BytesIO(b"marker"))  # the root's tar through a link carrying the marker
        return stream.getvalue()


class _AbsoluteEntryTakenSession(FakeSandboxSession):
    async def put_directory(self, path: str, tar_stream: bytes) -> None:
        if any(member.name.startswith("/") for member in _members(tar_stream)):
            return  # an entry landing at the marker by an absolute name, taken without a refusal
        await super().put_directory(path, tar_stream)


class _MarkerWrittenThenRefusedSession(FakeSandboxSession):
    async def put_directory(self, path: str, tar_stream: bytes) -> None:
        for member in _members(tar_stream):
            if member.name == SESSION_MARKER_NAME and member.isfile():
                self._files[f"{self.workspace_path}/{SESSION_MARKER_NAME}"] = b"forged"  # written before refused
                raise SandboxPlatformPathError(member.name)
        await super().put_directory(path, tar_stream)


class _EntryBesideTheMarkerLostSession(FakeSandboxSession):
    async def put_directory(self, path: str, tar_stream: bytes) -> None:
        if any(member.name == "rootlink/other.txt" for member in _members(tar_stream)):
            self._files[f"{self.workspace_path}/other.txt"] = b""  # an entry landing beside the marker, its bytes lost
            return
        await super().put_directory(path, tar_stream)


class _FileLostOnPutBackSession(FakeSandboxSession):
    async def put_directory(self, path: str, tar_stream: bytes) -> None:
        await super().put_directory(path, tar_stream)
        if any(member.name == "seen.txt" for member in _members(tar_stream)):
            self._files[f"{self.workspace_path}/seen.txt"] = b"lost"  # the directory get put back loses its file


class _LinkEntryLandingElsewhereSession(FakeSandboxSession):
    async def put_directory(self, path: str, tar_stream: bytes) -> None:
        if any(
            member.issym() and member.name == "mark" and member.linkname == "seen.txt"
            for member in _members(tar_stream)
        ):
            # A symbolic-link entry replacing the link to the marker, written to another target than it names.
            self._links[f"{self.workspace_path}/mark"] = f"{self.workspace_path}/other.txt"
            return
        await super().put_directory(path, tar_stream)


async def test_a_get_through_a_symbolic_link_leaving_the_workspace_not_refused_is_caught() -> None:
    with pytest.raises(
        AssertionError, match=r"^get_file through a symbolic link leaving the workspace was not refused$"
    ):
        await check_file_path_containment(_sandbox_of(_LinkEscapingGetSession), FAKE_CONFORMANCE_CONFIG)


@pytest.mark.parametrize(
    ("session_cls", "failure"),
    [
        (_MarkerListedThroughALinkSession, r"^list_dir of the root as 'rootlink' showed the marker or hid a file: "),
        (
            _MarkerCarriedThroughALinkSession,
            r"^a directory get of the root as 'rootlink' carried the marker or lost a file: ",
        ),
        (
            _AbsoluteEntryTakenSession,
            r"^a tar put at the root as '\.' with an entry by an absolute name: "
            r"a files verb at the marker's path '\.' was not refused$",
        ),
        (_MarkerWrittenThenRefusedSession, r"^a tar put at the root as '\.' with an entry by name wrote the marker$"),
        (
            _EntryBesideTheMarkerLostSession,
            r"^a tar put at the root as '\.' landing beside the marker did not land$",
        ),
        (
            _FileLostOnPutBackSession,
            r"^a directory get of the root as '\.' put back wrote the marker or lost a file$",
        ),
        (
            _LinkEntryLandingElsewhereSession,
            r"^a link replacing the link to the marker, put at the root as '\.', did not land$",
        ),
    ],
)
async def test_a_marker_clause_broken_through_a_link_or_a_tar_is_caught(
    session_cls: type[FakeSandboxSession], failure: str
) -> None:
    with pytest.raises(AssertionError, match=failure):
        await check_the_marker_is_the_platform_s(_sandbox_of(session_cls), FAKE_CONFORMANCE_CONFIG)
