"""The session checks have teeth: each FAILS loudly against a provider that breaks exactly the
session property it certifies.

These drive the checks of :mod:`tai42_kit.sandbox.conformance_session` against deliberately
non-conformant fakes: one that offers other facets than its config says, lets an
ephemeral workspace outlive its session, destroys a persistent one at its reap or brings it up
without what its disks held, keeps a reaped session resolvable, answers a file where nothing is, alters a
stored one or fails its read, answers a file as a directory and fails the path under it, makes no
symbolic link, answers a link as a file, reads or writes another file than the resolved path names,
answers a directory as a file, accepts a spec it should reject, runs two sessions in one workspace,
drops its sessions' expiry, lists, gets or puts a directory wrongly, reaps nothing, fails a
command, its ``pwd`` among them, or answers nothing at a file just put.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Sequence
from typing import ClassVar

import pytest
from pydantic import SecretStr
from tai42_contract.sandbox import (
    SESSION_MARKER_NAME,
    ExecResult,
    SandboxError,
    SandboxFileNotFoundError,
    SandboxSessionSpec,
)

from tai42_kit.sandbox import ClaimRenewal, KitSandboxSession, ProviderRef
from tai42_kit.sandbox.conformance_harness import with_permissive_policy
from tai42_kit.sandbox.conformance_session import (
    check_capabilities,
    check_ephemeral_dies_with_its_session,
    check_file_transfer,
    check_list_dir_and_directory_transfer,
    check_persistent_survives_reap,
    check_reap_and_destroy,
    check_spec_rejection,
    check_touch_extends,
    check_two_sessions_at_once,
    check_workspace_path,
)
from tai42_kit.sandbox.ledger import SessionRow
from tai42_kit.sandbox.session import PathEntry

from .fakes import (
    FAKE_CONFORMANCE_CONFIG,
    AlteringFileSandbox,
    CommandFailingSandbox,
    EmptyDirectorySandbox,
    EmptyListingSandbox,
    EveryRowReapingSandbox,
    ExpiryDroppingSandbox,
    FakeSandbox,
    FakeSandboxSession,
    NothingReapingSandbox,
    PhantomFileSandbox,
    ReadFailingSandbox,
    fake_config,
    session_spec,
)


class _FileOnlySession(FakeSandboxSession):
    async def stat_path(self, path: str) -> PathEntry | None:
        entry = await super().stat_path(path)
        return PathEntry("file", None) if entry == PathEntry("directory", None) else entry  # a directory as a file

    async def get_file(self, path: str) -> bytes:
        if any(name.startswith(f"{path}/") for name in self._files):
            raise SandboxError(f"{path} is not a readable file")  # a directory that should be refused by its class
        return await super().get_file(path)


class _FileOnlySandbox(FakeSandbox):
    session_cls: ClassVar[type[FakeSandboxSession]] = _FileOnlySession


class _UnderAFileFaultSession(FakeSandboxSession):
    async def stat_path(self, path: str) -> PathEntry | None:
        if path.endswith("/afile") and path in self._files:
            return PathEntry("directory", None)  # a file answered as a directory
        if path.endswith("/afile/inner.txt"):
            raise SandboxError(f"stat of {path!r} failed: Not a directory")  # so the path under it fails
        return await super().stat_path(path)


class _UnderAFileFaultSandbox(FakeSandbox):
    session_cls: ClassVar[type[FakeSandboxSession]] = _UnderAFileFaultSession


class _UnlinkableSession(FakeSandboxSession):
    async def exec(
        self,
        argv: Sequence[str],
        *,
        cwd: str,
        env: dict[str, SecretStr] | None = None,
        stdin: bytes | None = None,
        timeout_seconds: float,
        output_max_bytes: int,
    ) -> ExecResult:
        if list(argv[:2]) == ["ln", "-s"]:
            return ExecResult(exit_code=1, stdout="", stderr="ln: refused")  # no symbolic link can be made
        return await super().exec(
            argv,
            cwd=cwd,
            env=env,
            stdin=stdin,
            timeout_seconds=timeout_seconds,
            output_max_bytes=output_max_bytes,
        )


class _UnlinkableSandbox(FakeSandbox):
    session_cls: ClassVar[type[FakeSandboxSession]] = _UnlinkableSession


class _LinkReadAsItselfSession(FakeSandboxSession):
    async def stat_path(self, path: str) -> PathEntry | None:
        if path.endswith("/link.txt"):
            return PathEntry("file", None)  # a link answered as a file
        return await super().stat_path(path)

    async def get_file(self, path: str) -> bytes:
        if path.endswith("/link.txt"):
            return b"link.txt"  # the link's own text, not what it resolves to
        return await super().get_file(path)


class _LinkReadAsItselfSandbox(FakeSandbox):
    session_cls: ClassVar[type[FakeSandboxSession]] = _LinkReadAsItselfSession


class _LinkOnThePathNotFollowedOnGetSession(FakeSandboxSession):
    async def get_file(self, path: str) -> bytes:
        if path.endswith("/held/b.txt"):
            return b""  # a get at the resolved path that reads another file than it names
        return await super().get_file(path)


class _LinkOnThePathNotFollowedOnGetSandbox(FakeSandbox):
    session_cls: ClassVar[type[FakeSandboxSession]] = _LinkOnThePathNotFollowedOnGetSession


class _LinkOnThePathNotFollowedOnPutSession(FakeSandboxSession):
    async def put_file(self, path: str, data: bytes, *, existing_directory: str) -> None:
        if path.endswith("/held/c.txt"):
            # A put at the resolved path that writes nothing of its data.
            await super().put_file(path, b"", existing_directory=existing_directory)
            return
        await super().put_file(path, data, existing_directory=existing_directory)


class _LinkOnThePathNotFollowedOnPutSandbox(FakeSandbox):
    session_cls: ClassVar[type[FakeSandboxSession]] = _LinkOnThePathNotFollowedOnPutSession


class _DirectoryReadAsAFileSession(FakeSandboxSession):
    async def stat_path(self, path: str) -> PathEntry | None:
        entry = await super().stat_path(path)
        if path.endswith("/held") and entry is not None:
            return PathEntry("file", None)  # a directory answered as a file
        return entry

    async def get_file(self, path: str) -> bytes:
        if path.endswith("/held"):
            return b""  # a directory read as an empty file
        return await super().get_file(path)


class _DirectoryReadAsAFileSandbox(FakeSandbox):
    session_cls: ClassVar[type[FakeSandboxSession]] = _DirectoryReadAsAFileSession


class _ClingySandbox(FakeSandbox):
    """A provider that fails to forget a reaped session — get_session still
    resolves it."""

    def __init__(self) -> None:
        super().__init__()
        self._seen: dict[str, KitSandboxSession] = {}

    async def create_session(self, spec: SandboxSessionSpec) -> KitSandboxSession:
        session = await super().create_session(spec)
        self._seen[session.id] = session
        return session

    async def get_session(self, session_id: str) -> KitSandboxSession:
        return self._seen[session_id]


async def test_a_missing_file_that_does_not_raise_is_caught() -> None:
    with pytest.raises(AssertionError, match="get_file on a miss"):
        await check_file_transfer(with_permissive_policy(PhantomFileSandbox()), FAKE_CONFORMANCE_CONFIG)


async def test_a_directory_read_as_a_file_not_refused_by_its_class_is_caught() -> None:
    with pytest.raises(AssertionError, match="get_file of a directory raised SandboxError"):
        await check_file_transfer(with_permissive_policy(_FileOnlySandbox()), FAKE_CONFORMANCE_CONFIG)


async def test_a_path_under_a_file_not_refused_as_a_miss_is_caught() -> None:
    with pytest.raises(AssertionError, match="get_file of a path under a file raised SandboxError"):
        await check_file_transfer(with_permissive_policy(_UnderAFileFaultSandbox()), FAKE_CONFORMANCE_CONFIG)


async def test_a_symbolic_link_that_cannot_be_made_is_caught() -> None:
    with pytest.raises(
        AssertionError, match=r"^the symbolic link 'link\.txt' could not be made \(exit 1\): ln: refused$"
    ):
        await check_file_transfer(with_permissive_policy(_UnlinkableSandbox()), FAKE_CONFORMANCE_CONFIG)


@pytest.mark.parametrize(
    ("sandbox_cls", "failure"),
    [
        (_LinkReadAsItselfSandbox, r"^get_file of a symbolic link did not read what it resolves to$"),
        (
            _LinkOnThePathNotFollowedOnGetSandbox,
            r"^get_file through a symbolic link on the path did not read what it resolves to$",
        ),
        (
            _LinkOnThePathNotFollowedOnPutSandbox,
            r"^put_file through a symbolic link on the path did not write what it resolves to$",
        ),
        (_DirectoryReadAsAFileSandbox, r"^get_file of a directory did not raise SandboxIsADirectoryError$"),
    ],
)
async def test_a_file_read_or_written_not_as_its_path_resolves_is_caught(
    sandbox_cls: type[FakeSandbox], failure: str
) -> None:
    with pytest.raises(AssertionError, match=failure):
        await check_file_transfer(with_permissive_policy(sandbox_cls()), FAKE_CONFORMANCE_CONFIG)


async def test_a_provider_that_does_not_offer_what_its_config_supports_is_caught() -> None:
    sandbox = FakeSandbox()
    config = fake_config(FakeSandbox(reject_caps=False))
    with pytest.raises(AssertionError, match="not what its config supports"):
        await check_capabilities(with_permissive_policy(sandbox), config)


async def test_an_ephemeral_workspace_that_outlives_its_session_is_caught() -> None:
    with pytest.raises(AssertionError, match="ephemeral workspace outlived"):
        await check_ephemeral_dies_with_its_session(
            with_permissive_policy(FakeSandbox(ephemeral_persists=True)), FAKE_CONFORMANCE_CONFIG
        )


async def test_a_reap_that_destroys_a_persistent_session_is_caught() -> None:
    with pytest.raises(AssertionError, match="a persistent session's reap did not leave it asleep"):
        await check_persistent_survives_reap(with_permissive_policy(EveryRowReapingSandbox()), FAKE_CONFORMANCE_CONFIG)


async def test_a_persistent_home_that_does_not_survive_reap_is_caught() -> None:
    with pytest.raises(AssertionError, match="a persistent home did not survive reap"):
        await check_persistent_survives_reap(with_permissive_policy(_FreshDiskSandbox(1)), FAKE_CONFORMANCE_CONFIG)


async def test_a_reaped_session_still_resolvable_is_caught() -> None:
    with pytest.raises(AssertionError, match="reaped session was still resolvable"):
        await check_reap_and_destroy(with_permissive_policy(_ClingySandbox()), FAKE_CONFORMANCE_CONFIG)


async def test_a_spec_the_provider_should_reject_but_accepts_is_caught() -> None:
    config = dataclasses.replace(FAKE_CONFORMANCE_CONFIG, reject_specs=[session_spec(workspace_key="capped", cpu=1.0)])
    with pytest.raises(AssertionError, match="was not rejected"):
        await check_spec_rejection(with_permissive_policy(FakeSandbox(reject_caps=False)), config)


class _DirectoryAlteringSession(FakeSandboxSession):
    """A session whose directory put lands each file with a byte appended."""

    async def put_directory(self, path: str, tar_stream: bytes) -> None:
        await super().put_directory(path, tar_stream)
        prefix = path.rstrip("/") + "/"
        for name in [name for name in self._files if name.startswith(prefix)]:
            self._files[name] += b"~"


class _DirectoryAlteringSandbox(FakeSandbox):
    session_cls: ClassVar[type[FakeSandboxSession]] = _DirectoryAlteringSession


class _FreshDiskSandbox(FakeSandbox):
    """A provider whose every compute comes up with the key's ``freshened`` disk emptied but for its marker."""

    def __init__(self, freshened: int) -> None:
        super().__init__()
        self._freshened = freshened

    async def _create_compute(
        self, row: SessionRow, spec: SandboxSessionSpec, way_host_addresses: Sequence[str], renew: ClaimRenewal
    ) -> ProviderRef:
        if spec.durability == "persistent":
            disk = self.disks_of(row.workspace_key)[self._freshened]
            for name in [name for name in disk if not name.endswith(SESSION_MARKER_NAME)]:
                del disk[name]
        return await super()._create_compute(row, spec, way_host_addresses, renew)


class _SharedWorkspaceSession(FakeSandboxSession):
    """A session whose workspace is one path, whatever its key."""

    @property
    def workspace_path(self) -> str:
        return "/ws/shared"


class _SharedWorkspaceSandbox(FakeSandbox):
    """A provider whose sessions all work in one workspace: one path and one file map."""

    session_cls: ClassVar[type[FakeSandboxSession]] = _SharedWorkspaceSession

    def __init__(self) -> None:
        super().__init__()
        self._shared_files: dict[str, bytes] = {}

    async def _create_compute(
        self, row: SessionRow, spec: SandboxSessionSpec, way_host_addresses: Sequence[str], renew: ClaimRenewal
    ) -> ProviderRef:
        ref = await super()._create_compute(row, spec, way_host_addresses, renew)
        self.sessions[str(ref["id"])]._files = self._shared_files
        return ref


class _PutFileUnseenSession(FakeSandboxSession):
    async def stat_path(self, path: str) -> PathEntry | None:
        if path in self._files:
            return None  # a file just put answered as nothing
        return await super().stat_path(path)


class _PutFileUnseenSandbox(FakeSandbox):
    session_cls: ClassVar[type[FakeSandboxSession]] = _PutFileUnseenSession


async def test_a_file_just_put_answered_as_nothing_is_caught() -> None:
    with pytest.raises(AssertionError, match=r"^a file put into the workspace did not come back as it was put$"):
        await check_file_transfer(with_permissive_policy(_PutFileUnseenSandbox()), FAKE_CONFORMANCE_CONFIG)


async def test_a_file_that_does_not_come_back_as_put_is_caught() -> None:
    with pytest.raises(AssertionError, match=r"^a file put into the workspace did not come back as it was put$"):
        await check_file_transfer(with_permissive_policy(AlteringFileSandbox()), FAKE_CONFORMANCE_CONFIG)


async def test_a_persistent_workspace_that_does_not_survive_reap_is_caught() -> None:
    with pytest.raises(AssertionError, match="a persistent workspace did not survive reap") as caught:
        await check_persistent_survives_reap(with_permissive_policy(_FreshDiskSandbox(0)), FAKE_CONFORMANCE_CONFIG)
    assert isinstance(caught.value.__cause__, SandboxFileNotFoundError)


async def test_a_persistent_workspace_read_failing_otherwise_fails_the_check_with_its_failure() -> None:
    with pytest.raises(SandboxError, match=r"^the read failed$"):
        await check_persistent_survives_reap(with_permissive_policy(ReadFailingSandbox()), FAKE_CONFORMANCE_CONFIG)


async def test_a_persistent_workspace_whose_file_comes_back_altered_after_reap_is_caught() -> None:
    with pytest.raises(AssertionError, match="a persistent workspace did not survive reap"):
        await check_persistent_survives_reap(with_permissive_policy(AlteringFileSandbox()), FAKE_CONFORMANCE_CONFIG)


async def test_two_sessions_at_once_that_share_one_workspace_are_caught() -> None:
    with pytest.raises(AssertionError, match="two sessions at once shared a workspace"):
        await check_two_sessions_at_once(with_permissive_policy(_SharedWorkspaceSandbox()), FAKE_CONFORMANCE_CONFIG)


async def test_two_sessions_at_once_whose_command_fails_are_caught() -> None:
    sandbox = with_permissive_policy(CommandFailingSandbox("sleep"))
    with pytest.raises(AssertionError, match="two sessions executing at once did not both run"):
        await check_two_sessions_at_once(sandbox, FAKE_CONFORMANCE_CONFIG)


async def test_a_list_dir_that_does_not_report_the_directory_s_file_is_caught() -> None:
    with pytest.raises(AssertionError, match="list_dir did not report the directory's file"):
        await check_list_dir_and_directory_transfer(
            with_permissive_policy(EmptyListingSandbox()), FAKE_CONFORMANCE_CONFIG
        )


async def test_a_directory_get_that_does_not_carry_its_file_is_caught() -> None:
    with pytest.raises(AssertionError, match="a directory's tar stream did not carry its file"):
        await check_list_dir_and_directory_transfer(
            with_permissive_policy(EmptyDirectorySandbox()), FAKE_CONFORMANCE_CONFIG
        )


async def test_a_directory_put_that_does_not_land_is_caught() -> None:
    with pytest.raises(AssertionError, match="a directory put as a tar stream did not land"):
        await check_list_dir_and_directory_transfer(
            with_permissive_policy(_DirectoryAlteringSandbox()), FAKE_CONFORMANCE_CONFIG
        )


async def test_an_expired_session_the_reap_does_not_end_is_caught() -> None:
    with pytest.raises(AssertionError, match="an expired session was not reaped"):
        await check_reap_and_destroy(with_permissive_policy(NothingReapingSandbox()), FAKE_CONFORMANCE_CONFIG)


async def test_an_exec_whose_working_directory_cannot_be_read_is_caught() -> None:
    with pytest.raises(AssertionError, match="unset cwd did not default to workspace_path"):
        await check_workspace_path(with_permissive_policy(CommandFailingSandbox("pwd")), FAKE_CONFORMANCE_CONFIG)


async def test_a_session_whose_info_carries_no_expiry_fails_the_touch_check() -> None:
    with pytest.raises(AssertionError, match="touch did not extend expires_at"):
        await check_touch_extends(with_permissive_policy(ExpiryDroppingSandbox()), FAKE_CONFORMANCE_CONFIG)


async def test_a_session_whose_info_carries_no_expiry_cannot_be_expired_for_the_reap() -> None:
    with pytest.raises(AssertionError, match=r"session .* has no TTL to expire"):
        await check_reap_and_destroy(with_permissive_policy(ExpiryDroppingSandbox()), FAKE_CONFORMANCE_CONFIG)
