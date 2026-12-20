"""The bound, containment and marker checks have teeth: each FAILS loudly against a provider that
breaks exactly the property it certifies.

These drive the kit's bound, containment and marker checks against deliberately
non-conformant fakes: one that runs past the exec output bound or miscounts the bytes it dropped,
answers a file a refused transfer never put, alters a stored file, lists nothing, gets a directory
with no file, takes a tar entry landing at the marker, writes the marker while refusing the entry,
loses an entry landing beside it, loses a file on a directory get put back, lands a symbolic-link
entry replacing the link to the marker elsewhere than it names, answers a link leaving the workspace
with a target inside it, or runs a file verb past the transfer timeout, fails it with another error,
writes after it or runs the provider's put on past it.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Callable, Sequence
from typing import Any, ClassVar, cast

import pytest
from tai42_contract.sandbox import (
    SESSION_MARKER_NAME,
    ExecResult,
    SandboxDirEntry,
    SandboxError,
    SandboxPlatformPathError,
    SandboxRefusedError,
)

from tai42_kit.sandbox import KitSandboxSession, conformance_bounds
from tai42_kit.sandbox.conformance_bounds import (
    check_exec_output_bound,
    check_file_path_containment,
    check_put_file_bound,
    check_the_marker_is_the_platform_s,
    check_transfer_timeout,
)
from tai42_kit.sandbox.conformance_harness import (
    Primitive,
    delayed,
    overridden_settings,
    with_permissive_policy,
    wrapped_primitive,
)
from tai42_kit.sandbox.session import ManagedSandboxSession, PathEntry
from tai42_kit.sandbox.tar_stream import tar_members
from tai42_kit.time_testing import in_virtual_time

from .fakes import (
    FAKE_CONFORMANCE_CONFIG,
    AlteringFileSandbox,
    EmptyDirectorySandbox,
    EmptyListingSandbox,
    FakeSandbox,
    FakeSandboxSession,
    PhantomFileSandbox,
    permissive_sandbox_handing,
    permissive_sandbox_of,
)


class _BoundIgnoringSession(FakeSandboxSession):
    """A session whose one-shot exec returns its whole output past the exec output bound."""

    async def _exec(
        self,
        argv: Sequence[str],
        *,
        cwd: str,
        stdin: bytes | None = None,
        timeout_seconds: float,
        max_output_bytes: int,
    ) -> ExecResult:
        return await super()._exec(
            argv, cwd=cwd, stdin=stdin, timeout_seconds=timeout_seconds, max_output_bytes=1 << 62
        )


class _BoundIgnoringSandbox(FakeSandbox):
    session_cls: ClassVar[type[FakeSandboxSession]] = _BoundIgnoringSession


class _DropMiscountingSession(FakeSandboxSession):
    """A session whose one-shot exec cut at the bound reports no byte dropped."""

    async def _exec(
        self,
        argv: Sequence[str],
        *,
        cwd: str,
        stdin: bytes | None = None,
        timeout_seconds: float,
        max_output_bytes: int,
    ) -> ExecResult:
        result = await super()._exec(
            argv, cwd=cwd, stdin=stdin, timeout_seconds=timeout_seconds, max_output_bytes=max_output_bytes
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


class _LinkEscapeAnsweredInsideSession(FakeSandboxSession):
    async def _stat(self, path: str) -> PathEntry | None:
        entry = await super()._stat(path)
        if entry is not None and entry.link_target == "/":
            return PathEntry("symlink", self.workspace_path)  # a link to "/" answered as a link to the workspace
        return entry


async def test_a_link_leaving_the_workspace_answered_with_a_target_inside_it_is_caught() -> None:
    with pytest.raises(
        AssertionError, match=r"^get_file through a symbolic link to '/' leaving the workspace was not refused$"
    ):
        await check_file_path_containment(
            permissive_sandbox_of(_LinkEscapeAnsweredInsideSession), FAKE_CONFORMANCE_CONFIG
        )


class _LinkUnderAFileOutsideAnsweredMissingSession(FakeSandboxSession):
    async def _stat(self, path: str) -> PathEntry | None:
        entry = await super()._stat(path)
        if entry is not None and entry.link_target == "/etc/passwd/x":
            return None  # a link whose target lies under a file outside answered as nothing there
        return entry


async def test_a_link_leaving_the_workspace_under_a_file_answered_as_a_miss_is_caught() -> None:
    with pytest.raises(
        AssertionError,
        match=r"^get_file through a symbolic link to '/etc/passwd/x' leaving the workspace was not refused$",
    ):
        await check_file_path_containment(
            permissive_sandbox_of(_LinkUnderAFileOutsideAnsweredMissingSession), FAKE_CONFORMANCE_CONFIG
        )


class _AbsoluteEntryTakenSession(KitSandboxSession):
    async def put_file(self, path: str, data: bytes, *, directory: bool = False) -> None:
        if directory and any(member.name.startswith("/") for member in tar_members(data)):
            return  # an entry landing at the marker by an absolute name, taken without a refusal
        await super().put_file(path, data, directory=directory)


class _MarkerWrittenThenRefusedSession(KitSandboxSession):
    async def put_file(self, path: str, data: bytes, *, directory: bool = False) -> None:
        try:
            await super().put_file(path, data, directory=directory)
        except SandboxPlatformPathError:
            if directory:
                marker = f"{self.workspace_path}/{SESSION_MARKER_NAME}"
                await (await self._read_runtime())._put_file(marker, b"forged", existing_directory=self.workspace_path)
            raise


class _EntryBesideTheMarkerLostSession(FakeSandboxSession):
    async def _put_directory(self, path: str, tar_stream: bytes, *, existing_directory: str) -> None:
        if any(member.name == "rootlink/other.txt" for member in tar_members(tar_stream)):
            self._files[f"{self.workspace_path}/other.txt"] = b""  # an entry landing beside the marker, its bytes lost
            return
        await super()._put_directory(path, tar_stream, existing_directory=existing_directory)


class _FileLostOnPutBackSession(FakeSandboxSession):
    async def _put_directory(self, path: str, tar_stream: bytes, *, existing_directory: str) -> None:
        await super()._put_directory(path, tar_stream, existing_directory=existing_directory)
        if any(member.name == "./seen.txt" for member in tar_members(tar_stream)):
            self._files[f"{self.workspace_path}/seen.txt"] = b"lost"  # the directory get put back loses its file


class _LinkEntryLandingElsewhereSession(FakeSandboxSession):
    async def _put_directory(self, path: str, tar_stream: bytes, *, existing_directory: str) -> None:
        if any(
            member.issym() and member.name == "mark" and member.linkname == "seen.txt"
            for member in tar_members(tar_stream)
        ):
            # A symbolic-link entry replacing the link to the marker, written to another target than it names.
            self._links[f"{self.workspace_path}/mark"] = "other.txt"
            return
        await super()._put_directory(path, tar_stream, existing_directory=existing_directory)


@pytest.mark.parametrize(
    ("session_cls", "failure"),
    [
        (
            _AbsoluteEntryTakenSession,
            r"^a tar put at the root as '\.' with an entry by an absolute name: "
            r"a files verb at the marker's path '\.' was not refused$",
        ),
        (_MarkerWrittenThenRefusedSession, r"^a tar put at the root as '\.' with an entry by name wrote the marker$"),
    ],
)
async def test_a_tar_entry_at_the_marker_taken_or_written_is_caught(
    session_cls: type[KitSandboxSession], failure: str
) -> None:
    with pytest.raises(AssertionError, match=failure):
        await check_the_marker_is_the_platform_s(permissive_sandbox_handing(session_cls), FAKE_CONFORMANCE_CONFIG)


class _FileThroughTheTarSLinkSession(FakeSandboxSession):
    async def _put_directory(self, path: str, tar_stream: bytes, *, existing_directory: str) -> None:
        await super()._put_directory(path, tar_stream, existing_directory=existing_directory)
        if any(member.isfile() and member.name == "m" for member in tar_members(tar_stream)):
            # A file entry written through the tar's link at its name, onto the marker, the link left standing.
            self._files.pop(f"{self.workspace_path}/m", None)
            self._links[f"{self.workspace_path}/m"] = SESSION_MARKER_NAME
            self._files[f"{self.workspace_path}/{SESSION_MARKER_NAME}"] = b"mine"


@pytest.mark.parametrize(
    ("session_cls", "failure"),
    [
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
        (
            _FileThroughTheTarSLinkSession,
            r"^a file replacing the tar's link to the marker, put at the root as '\.', did not land$",
        ),
    ],
)
async def test_a_marker_clause_broken_through_a_link_or_a_tar_is_caught(
    session_cls: type[FakeSandboxSession], failure: str
) -> None:
    with pytest.raises(AssertionError, match=failure):
        await check_the_marker_is_the_platform_s(permissive_sandbox_of(session_cls), FAKE_CONFORMANCE_CONFIG)


class _NoTransferTimeoutSession(KitSandboxSession):
    """A handle whose file verbs of ``unbounded`` run past the transfer timeout."""

    unbounded: ClassVar[str]

    @contextlib.asynccontextmanager
    async def _unbounded(self) -> AsyncIterator[None]:
        with overridden_settings(self._sandbox, file_transfer_timeout_seconds=30.0):
            yield

    async def get_file(self, path: str, *, directory: bool = False) -> bytes:
        async with self._unbounded_for("directory get" if directory else "get_file"):
            return await super().get_file(path, directory=directory)

    async def put_file(self, path: str, data: bytes, *, directory: bool = False) -> None:
        async with self._unbounded_for("directory put" if directory else "put_file"):
            await super().put_file(path, data, directory=directory)

    async def list_dir(self, path: str) -> list[SandboxDirEntry]:
        async with self._unbounded_for("list_dir"):
            return await super().list_dir(path)

    def _unbounded_for(self, verb: str) -> contextlib.AbstractAsyncContextManager[None]:
        return self._unbounded() if verb == self.unbounded else contextlib.nullcontext()


@pytest.mark.parametrize("verb", ["get_file", "put_file", "list_dir", "directory get", "directory put"])
async def test_a_file_verb_that_runs_past_the_transfer_timeout_is_caught(
    verb: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(conformance_bounds, "_TRANSFER_LATE_SECONDS", 0.3)
    monkeypatch.setattr(_NoTransferTimeoutSession, "unbounded", verb, raising=False)
    with pytest.raises(AssertionError, match=rf"^a {verb} past the transfer timeout was not ended there$"):
        await check_transfer_timeout(permissive_sandbox_handing(_NoTransferTimeoutSession), FAKE_CONFORMANCE_CONFIG)


class _OtherTimeoutErrorSession(KitSandboxSession):
    """A handle whose get that timed out raises ``error``."""

    error: ClassVar[SandboxError]

    async def get_file(self, path: str, *, directory: bool = False) -> bytes:
        try:
            return await super().get_file(path, directory=directory)
        except SandboxError as timed_out:
            raise self.error from timed_out


@pytest.mark.parametrize(
    "error",
    [
        SandboxError("the transfer failed"),
        SandboxRefusedError("the transfer of held.txt exceeded its 0.1s timeout"),
    ],
)
async def test_a_transfer_timeout_raised_as_another_error_is_caught(
    error: SandboxError, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_OtherTimeoutErrorSession, "error", error, raising=False)
    with pytest.raises(AssertionError, match=r"^a get_file past the transfer timeout raised another error: ") as caught:
        await check_transfer_timeout(permissive_sandbox_handing(_OtherTimeoutErrorSession), FAKE_CONFORMANCE_CONFIG)
    assert caught.value.__cause__ is error


class _LateWriteSession(KitSandboxSession):
    """A handle whose put that timed out writes its data all the same."""

    async def put_file(self, path: str, data: bytes, *, directory: bool = False) -> None:
        try:
            await super().put_file(path, data, directory=directory)
        except SandboxError:
            [runtime] = cast(FakeSandbox, self._sandbox).sessions.values()
            runtime._files[f"{self.workspace_path}/held.txt"] = b"late"
            raise


async def test_a_put_that_timed_out_and_still_wrote_is_caught() -> None:
    with pytest.raises(AssertionError, match=r"^a put that timed out changed its file$"):
        await check_transfer_timeout(permissive_sandbox_handing(_LateWriteSession), FAKE_CONFORMANCE_CONFIG)


def _run_to_its_end(primitive: Primitive) -> Primitive:
    """``primitive`` called so that a cancel of its caller waits for it to end, then goes on."""

    async def _unheld(*args: Any, **kwargs: Any) -> Any:
        call = asyncio.ensure_future(primitive(*args, **kwargs))
        try:
            return await asyncio.shield(call)
        except asyncio.CancelledError:
            await call
            raise

    return _unheld


class _UnheldRuntime:
    """``runtime`` with its put primitives not held to the timeout of the verb that calls them."""

    def __init__(self, runtime: ManagedSandboxSession) -> None:
        self._runtime = runtime
        self._put_file = _run_to_its_end(runtime._put_file)
        self._put_directory = _run_to_its_end(runtime._put_directory)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._runtime, name)


class _UnheldPrimitiveSession(KitSandboxSession):
    """A handle whose puts run the provider's primitive to its end past the transfer timeout."""

    async def _read_runtime(self) -> ManagedSandboxSession:
        return cast(ManagedSandboxSession, _UnheldRuntime(await super()._read_runtime()))


@in_virtual_time
async def test_a_put_whose_provider_primitive_runs_on_past_the_transfer_timeout_is_caught(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(conformance_bounds, "_TRANSFER_LATE_SECONDS", 0.3)
    with pytest.raises(AssertionError, match=r"^a put that timed out changed its file$"):
        await check_transfer_timeout(permissive_sandbox_handing(_UnheldPrimitiveSession), FAKE_CONFORMANCE_CONFIG)


async def test_the_transfer_timeout_case_gives_each_runtime_session_its_own_primitives_back() -> None:
    sandbox = permissive_sandbox_of(FakeSandboxSession)
    await check_transfer_timeout(sandbox, FAKE_CONFORMANCE_CONFIG)
    [runtime] = sandbox.sessions.values()
    assert not {"_get_file", "_put_file", "_get_directory", "_put_directory", "_list_dir"} & set(vars(runtime))


@in_virtual_time
async def test_the_transfer_timeout_case_makes_a_runtime_session_built_again_late_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sandbox = permissive_sandbox_of(FakeSandboxSession)
    made_late: list[Primitive] = []
    late: list[Primitive] = []
    built_again_late = 0

    def _recorded(seconds: float) -> Callable[[Primitive], Primitive]:
        def _wrap(original: Primitive) -> Primitive:
            made_late.append(original)
            late.append(delayed(seconds)(original))
            return late[-1]

        return _wrap

    def _counted(build: Primitive) -> Primitive:
        async def _session(*args: Any, **kwargs: Any) -> ManagedSandboxSession:
            nonlocal built_again_late
            runtime: ManagedSandboxSession = await build(*args, **kwargs)
            built_again_late += runtime._get_file in late
            return runtime

        return _session

    monkeypatch.setattr(conformance_bounds, "delayed", _recorded)
    with wrapped_primitive(sandbox, "_session", _counted):
        await check_transfer_timeout(sandbox, FAKE_CONFORMANCE_CONFIG)
    [runtime] = sandbox.sessions.values()
    assert built_again_late
    assert made_late == [getattr(runtime, name) for name in conformance_bounds._TRANSFER_PRIMITIVES]
