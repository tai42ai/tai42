"""The disk checks have teeth: each FAILS loudly against a provider that breaks exactly the
disk property it certifies.

These drive the checks of :mod:`tai42_kit.sandbox.conformance_disks` against deliberately
non-conformant fakes: one that alters a stored file, refuses a home disk without naming the
facet, lets a file verb reach the home disk, keeps a slept session running or its row's cause
off the listing, drops a slept session's disk or fails its read, removes a held key's disks or
refuses that with another text, or keeps a removed key's disks.
"""

from __future__ import annotations

from typing import ClassVar

import pytest
from tai42_contract.sandbox import (
    SandboxError,
    SandboxFileNotFoundError,
    SandboxSessionSpec,
    SandboxSpecRejectedError,
    SandboxWorkspaceHeldError,
)

from tai42_kit.sandbox import ManagedSandboxSession
from tai42_kit.sandbox.conformance_disks import (
    check_one_disk_without_home_path,
    check_remove_workspace,
    check_sleep_and_wake_with_the_new_spec,
    check_two_disks_with_home_path,
)
from tai42_kit.sandbox.conformance_harness import with_permissive_policy
from tai42_kit.sandbox.ledger import SessionRow

from .fakes import (
    FAKE_CONFORMANCE_CONFIG,
    AlteringFileSandbox,
    CauseDroppingSandbox,
    FakeSandbox,
    FakeSandboxSession,
    ReadFailingSandbox,
)


class _HomeRefusingSandbox(FakeSandbox):
    """A provider that refuses a spec naming a ``home_path`` with ``refusal``."""

    refusal: ClassVar[str] = "home_path: a second disk is not offered"

    async def _create_session_resources(self, spec: SandboxSessionSpec) -> ManagedSandboxSession:
        if spec.home_path is not None:
            raise SandboxSpecRejectedError(self.refusal)
        return await super()._create_session_resources(spec)


class _UnnamedHomeRefusingSandbox(_HomeRefusingSandbox):
    refusal: ClassVar[str] = "a second disk is not offered"


class _HomeHoldingSession(FakeSandboxSession):
    """A session whose workspace is the directory that holds its home disk."""

    @property
    def workspace_path(self) -> str:
        return "/home"


class _HomeHoldingSandbox(FakeSandbox):
    session_cls: ClassVar[type[FakeSandboxSession]] = _HomeHoldingSession


class _ServedHomeSession(_HomeHoldingSession):
    """A home-holding session whose home disk holds a profile the file verbs serve."""

    async def put_file(self, path: str, data: bytes, *, existing_directory: str) -> None:
        await super().put_file(path, data, existing_directory=existing_directory)
        self._files["/home/conformance/.profile"] = b"profile"


class _ServedHomeSandbox(FakeSandbox):
    session_cls: ClassVar[type[FakeSandboxSession]] = _ServedHomeSession


class _NeverSleepingSandbox(FakeSandbox):
    """A provider whose ``sleep_session`` leaves the session running."""

    async def sleep_session(self, session_id: str) -> None:
        return None


class _HeldKeyRemovingSandbox(FakeSandbox):
    """A provider whose ``remove_workspace`` removes a key's disks while a row holds it."""

    async def remove_workspace(self, workspace_key: str) -> None:
        await self._remove_workspace_disks(workspace_key)


class _OtherTextHeldSandbox(FakeSandbox):
    """A provider whose refusal of a held key's ``remove_workspace`` names the row asleep while it runs."""

    async def remove_workspace(self, workspace_key: str) -> None:
        raise SandboxWorkspaceHeldError(workspace_key, "asleep")


class _DiskDroppingSleepSandbox(FakeSandbox):
    """A provider whose sleep removes the slept key's disks."""

    async def _sleep_session_resources(self, row: SessionRow, runtime: ManagedSandboxSession | None) -> None:
        await super()._sleep_session_resources(row, runtime)
        await self._remove_workspace_disks(row.workspace_key)


class _DiskKeepingSandbox(FakeSandbox):
    """A provider whose removal of a key's disks keeps them."""

    async def _remove_workspace_disks(self, workspace_key: str) -> None:
        return None


async def test_a_one_disk_session_that_does_not_round_trip_a_file_is_caught() -> None:
    with pytest.raises(AssertionError, match="a one-disk session did not round-trip a file"):
        await check_one_disk_without_home_path(with_permissive_policy(AlteringFileSandbox()), FAKE_CONFORMANCE_CONFIG)


async def test_a_home_path_refused_naming_the_facet_passes() -> None:
    sandbox = with_permissive_policy(_HomeRefusingSandbox())
    await check_two_disks_with_home_path(sandbox, FAKE_CONFORMANCE_CONFIG)
    assert sandbox.created_specs == []


async def test_a_home_path_refused_without_naming_the_facet_is_caught() -> None:
    with pytest.raises(AssertionError, match="a refused home_path spec does not name the facet"):
        await check_two_disks_with_home_path(
            with_permissive_policy(_UnnamedHomeRefusingSandbox()), FAKE_CONFORMANCE_CONFIG
        )


async def test_a_file_verb_that_reaches_the_home_disk_is_caught() -> None:
    with pytest.raises(AssertionError, match="a file verb reached the home disk"):
        await check_two_disks_with_home_path(with_permissive_policy(_HomeHoldingSandbox()), FAKE_CONFORMANCE_CONFIG)


async def test_a_file_verb_that_serves_the_home_disk_is_caught() -> None:
    with pytest.raises(AssertionError, match="a file verb served the home disk"):
        await check_two_disks_with_home_path(with_permissive_policy(_ServedHomeSandbox()), FAKE_CONFORMANCE_CONFIG)


async def test_a_sleep_that_leaves_the_session_running_is_caught() -> None:
    with pytest.raises(AssertionError, match="a slept session's row does not read asleep by its sleep"):
        await check_sleep_and_wake_with_the_new_spec(
            with_permissive_policy(_NeverSleepingSandbox()), FAKE_CONFORMANCE_CONFIG
        )


async def test_a_listing_without_the_slept_row_s_cause_is_caught() -> None:
    with pytest.raises(AssertionError, match="list_sessions does not carry the slept row's state_cause"):
        await check_sleep_and_wake_with_the_new_spec(
            with_permissive_policy(CauseDroppingSandbox()), FAKE_CONFORMANCE_CONFIG
        )


async def test_a_sleep_that_drops_the_session_s_disk_is_caught() -> None:
    with pytest.raises(AssertionError, match="a slept session's disk did not survive its sleep") as caught:
        await check_sleep_and_wake_with_the_new_spec(
            with_permissive_policy(_DiskDroppingSleepSandbox()), FAKE_CONFORMANCE_CONFIG
        )
    assert isinstance(caught.value.__cause__, SandboxFileNotFoundError)


async def test_a_slept_disk_read_failing_otherwise_fails_the_check_with_its_failure() -> None:
    with pytest.raises(SandboxError, match=r"^the read failed$"):
        await check_sleep_and_wake_with_the_new_spec(
            with_permissive_policy(ReadFailingSandbox()), FAKE_CONFORMANCE_CONFIG
        )


async def test_a_slept_disk_that_gives_back_its_file_altered_is_caught() -> None:
    with pytest.raises(AssertionError, match="a slept session's disk did not survive its sleep"):
        await check_sleep_and_wake_with_the_new_spec(
            with_permissive_policy(AlteringFileSandbox()), FAKE_CONFORMANCE_CONFIG
        )


async def test_a_remove_workspace_that_runs_while_a_row_holds_the_key_is_caught() -> None:
    with pytest.raises(AssertionError, match="remove_workspace was not refused while a row holds the key"):
        await check_remove_workspace(with_permissive_policy(_HeldKeyRemovingSandbox()), FAKE_CONFORMANCE_CONFIG)


async def test_a_held_key_s_refusal_with_another_text_is_caught() -> None:
    with pytest.raises(AssertionError, match="a refused remove_workspace does not carry the contract's text"):
        await check_remove_workspace(with_permissive_policy(_OtherTextHeldSandbox()), FAKE_CONFORMANCE_CONFIG)


async def test_a_remove_workspace_that_keeps_the_key_s_disks_is_caught() -> None:
    with pytest.raises(AssertionError, match="remove_workspace left the key's disk"):
        await check_remove_workspace(with_permissive_policy(_DiskKeepingSandbox()), FAKE_CONFORMANCE_CONFIG)
