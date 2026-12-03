"""The bound, containment and marker checks have teeth: each FAILS loudly against a provider that
breaks exactly the property it certifies.

These drive the checks of :mod:`tai42_kit.sandbox.conformance_bounds` against deliberately
non-conformant fakes: one that runs past the exec output bound or miscounts the bytes it dropped,
answers a file a refused transfer never put, alters a stored file, lists nothing, gets a directory
with no file, serves a get through a symbolic link leaving the workspace, lists or carries the marker
through a link to the root, takes a tar entry landing at the marker, writes the marker while refusing
the entry, loses an entry landing beside it, loses a file on a directory get put back, or lands a
symbolic-link entry replacing the link to the marker elsewhere than it names.
"""

from __future__ import annotations

import io
import tarfile
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import ClassVar

import pytest
from pydantic import SecretStr
from tai42_contract.sandbox import SESSION_MARKER_NAME, ExecResult, SandboxDirEntry, SandboxPlatformPathError

from tai42_kit.sandbox.conformance_bounds import (
    check_exec_output_bound,
    check_file_path_containment,
    check_put_file_bound,
    check_the_marker_is_the_platform_s,
)

from .fakes import (
    FAKE_CONFORMANCE_CONFIG,
    AlteringFileSandbox,
    EmptyDirectorySandbox,
    EmptyListingSandbox,
    FakeSandbox,
    FakeSandboxSession,
    PhantomFileSandbox,
    with_permissive_policy,
)


class _BoundIgnoringSession(FakeSandboxSession):
    """A session whose one-shot exec returns its whole output past the exec output bound."""

    async def exec(
        self,
        argv: Sequence[str],
        *,
        cwd: str | None = None,
        env: dict[str, SecretStr] | None = None,
        stdin: bytes | None = None,
        timeout_seconds: float,
        output_max_bytes: int,
    ) -> ExecResult:
        return await super().exec(
            argv, cwd=cwd, env=env, stdin=stdin, timeout_seconds=timeout_seconds, output_max_bytes=1 << 62
        )


class _BoundIgnoringSandbox(FakeSandbox):
    session_cls: ClassVar[type[FakeSandboxSession]] = _BoundIgnoringSession


class _DropMiscountingSession(FakeSandboxSession):
    """A session whose one-shot exec cut at the bound reports no byte dropped."""

    async def exec(
        self,
        argv: Sequence[str],
        *,
        cwd: str | None = None,
        env: dict[str, SecretStr] | None = None,
        stdin: bytes | None = None,
        timeout_seconds: float,
        output_max_bytes: int,
    ) -> ExecResult:
        result = await super().exec(
            argv, cwd=cwd, env=env, stdin=stdin, timeout_seconds=timeout_seconds, output_max_bytes=output_max_bytes
        )
        return result.model_copy(update={"output_bytes_dropped": 0})


class _DropMiscountingSandbox(FakeSandbox):
    session_cls: ClassVar[type[FakeSandboxSession]] = _DropMiscountingSession


async def test_a_one_shot_exec_that_runs_past_the_bound_is_caught() -> None:
    with pytest.raises(
        AssertionError, match="a one-shot exec's output past the bound was not cut and marked truncated"
    ):
        await check_exec_output_bound(with_permissive_policy(_BoundIgnoringSandbox()), FAKE_CONFORMANCE_CONFIG)


async def test_a_one_shot_exec_cut_at_the_bound_that_miscounts_its_drop_is_caught() -> None:
    with pytest.raises(AssertionError, match="a one-shot exec dropped 0 bytes, not the rest"):
        await check_exec_output_bound(with_permissive_policy(_DropMiscountingSandbox()), FAKE_CONFORMANCE_CONFIG)


async def test_a_file_answered_after_its_transfer_was_refused_is_caught() -> None:
    with pytest.raises(AssertionError, match="a refused transfer left its file"):
        await check_put_file_bound(with_permissive_policy(PhantomFileSandbox()), FAKE_CONFORMANCE_CONFIG)


async def test_a_read_through_an_absolute_path_that_does_not_give_back_the_bytes_put_is_caught() -> None:
    with pytest.raises(AssertionError, match="an absolute path inside the workspace did not resolve there"):
        await check_file_path_containment(with_permissive_policy(AlteringFileSandbox()), FAKE_CONFORMANCE_CONFIG)


async def test_a_listing_of_the_workspace_root_that_hides_a_file_is_caught() -> None:
    with pytest.raises(AssertionError, match=r"list_dir of the root as '\.' showed the marker or hid a file"):
        await check_the_marker_is_the_platform_s(with_permissive_policy(EmptyListingSandbox()), FAKE_CONFORMANCE_CONFIG)


async def test_a_directory_get_of_the_workspace_root_that_loses_a_file_is_caught() -> None:
    with pytest.raises(AssertionError, match=r"a directory get of the root as '\.' carried the marker or lost a file"):
        await check_the_marker_is_the_platform_s(
            with_permissive_policy(EmptyDirectorySandbox()), FAKE_CONFORMANCE_CONFIG
        )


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
