"""The disk checks have teeth: each FAILS loudly against a provider that breaks exactly the
disk property it certifies.

These drive the checks of :mod:`tai42_kit.sandbox.conformance_disks` against deliberately
non-conformant fakes: one that lets a file verb reach the home disk, keeps a slept session running
or its row's cause off the listing, drops what a slept session's disks hold, alters it or fails its
read, wakes a session with its old spec, takes a facet it does not offer or drops the row of a wake
it refuses, removes a held key's disks or refuses that with another text, or keeps a removed key's
disks.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, ClassVar

import pytest
from tai42_contract.sandbox import (
    SESSION_MARKER_NAME,
    SandboxError,
    SandboxFileNotFoundError,
    SandboxSessionSpec,
    SandboxWorkspaceHeldBySessionError,
)

from tai42_kit.sandbox import KitSandboxSession
from tai42_kit.sandbox.conformance_disks import (
    check_a_wake_applies_each_facet_of_the_new_spec,
    check_remove_workspace,
    check_sleep_and_wake_with_the_new_spec,
    check_the_home_is_served_by_no_file_verb,
)
from tai42_kit.sandbox.conformance_harness import with_permissive_policy
from tai42_kit.sandbox.session import PathEntry

from .broken_fakes import NeverSleepingSandbox, RowDroppingSandbox
from .fakes import (
    FAKE_CONFORMANCE_CONFIG,
    AlteringFileSandbox,
    CauseDroppingSandbox,
    FakeSandbox,
    FakeSandboxSession,
    ReadFailingSandbox,
    fake_config,
)


class _HomeHoldingSession(FakeSandboxSession):
    """A session whose workspace is the directory that holds its home disk."""

    @property
    def workspace_path(self) -> str:
        return "/home"


class _HomeHoldingSandbox(FakeSandbox):
    session_cls: ClassVar[type[FakeSandboxSession]] = _HomeHoldingSession


class _ServedHomeSession(_HomeHoldingSession):
    """A home-holding session whose file verbs serve the home's files."""

    async def stat_path(self, path: str) -> PathEntry | None:
        if path == self.home_path:
            return PathEntry("directory", None)
        disk, name = self._on_disk(path)
        return PathEntry("file", None) if name in disk else await super().stat_path(path)

    async def get_file(self, path: str) -> bytes:
        disk, name = self._on_disk(path)
        return disk[name]


class _ServedHomeSandbox(FakeSandbox):
    session_cls: ClassVar[type[FakeSandboxSession]] = _ServedHomeSession


class _HeldKeyRemovingSandbox(FakeSandbox):
    """A provider whose ``remove_workspace`` removes a key's disks while a row holds it."""

    async def remove_workspace(self, workspace_key: str) -> None:
        await self._remove_disks(workspace_key)


class _OtherHolderSandbox(FakeSandbox):
    """A provider whose refusal of a held key's ``remove_workspace`` names another session."""

    async def remove_workspace(self, workspace_key: str) -> None:
        raise SandboxWorkspaceHeldBySessionError(workspace_key, "sbx-other")


class _ContentDroppingSleepSandbox(FakeSandbox):
    """A provider whose sleep empties the slept key's disk ``dropped`` but for its marker."""

    dropped: ClassVar[int] = 0

    async def sleep_session(self, session_id: str) -> None:
        await super().sleep_session(session_id)
        disk = self.disks_of((await self.read_session(session_id)).workspace_key)[self.dropped]
        for name in [name for name in disk if not name.endswith(SESSION_MARKER_NAME)]:
            del disk[name]


class _HomeDroppingSleepSandbox(_ContentDroppingSleepSandbox):
    dropped: ClassVar[int] = 1


class _DiskKeepingSandbox(FakeSandbox):
    """A provider whose removal of a key's disks keeps them."""

    async def _remove_disks(self, workspace_key: str) -> None:
        return None


class _OldSpecWakingSandbox(FakeSandbox):
    """A provider whose wake keeps the facets ``kept`` of the session's first spec."""

    def __init__(self, kept: Sequence[str] = (), **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._kept = kept

    async def create_session(self, spec: SandboxSessionSpec) -> KitSandboxSession:
        if self.created_specs:
            spec = spec.model_copy(update={name: getattr(self.created_specs[0], name) for name in self._kept})
        return await super().create_session(spec)


async def test_a_file_verb_that_reaches_the_home_disk_is_caught() -> None:
    with pytest.raises(AssertionError, match="a file verb reached the home disk"):
        await check_the_home_is_served_by_no_file_verb(
            with_permissive_policy(_HomeHoldingSandbox()), FAKE_CONFORMANCE_CONFIG
        )


async def test_a_file_verb_that_serves_the_home_disk_is_caught() -> None:
    with pytest.raises(AssertionError, match="a file verb served the home disk"):
        await check_the_home_is_served_by_no_file_verb(
            with_permissive_policy(_ServedHomeSandbox()), FAKE_CONFORMANCE_CONFIG
        )


async def test_a_sleep_that_leaves_the_session_running_is_caught() -> None:
    with pytest.raises(AssertionError, match="a slept session's row does not read asleep by its sleep"):
        await check_sleep_and_wake_with_the_new_spec(
            with_permissive_policy(NeverSleepingSandbox()), FAKE_CONFORMANCE_CONFIG
        )


async def test_a_listing_without_the_slept_row_s_cause_is_caught() -> None:
    with pytest.raises(AssertionError, match="list_sessions does not carry the slept row's state_cause"):
        await check_sleep_and_wake_with_the_new_spec(
            with_permissive_policy(CauseDroppingSandbox()), FAKE_CONFORMANCE_CONFIG
        )


async def test_a_sleep_that_drops_what_the_workspace_holds_is_caught() -> None:
    with pytest.raises(AssertionError, match="a slept session's disk did not survive its sleep") as caught:
        await check_sleep_and_wake_with_the_new_spec(
            with_permissive_policy(_ContentDroppingSleepSandbox()), FAKE_CONFORMANCE_CONFIG
        )
    assert isinstance(caught.value.__cause__, SandboxFileNotFoundError)


async def test_a_sleep_that_drops_what_the_home_holds_is_caught() -> None:
    with pytest.raises(AssertionError, match="a slept session's disk did not survive its sleep: the home's file reads"):
        await check_sleep_and_wake_with_the_new_spec(
            with_permissive_policy(_HomeDroppingSleepSandbox()), FAKE_CONFORMANCE_CONFIG
        )


async def test_a_wake_that_keeps_the_old_labels_is_caught() -> None:
    with pytest.raises(AssertionError, match="the wake did not apply the new spec"):
        await check_sleep_and_wake_with_the_new_spec(
            with_permissive_policy(_OldSpecWakingSandbox(["labels"])), FAKE_CONFORMANCE_CONFIG
        )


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
    with pytest.raises(AssertionError, match="remove_workspace while a row holds the key was not refused"):
        await check_remove_workspace(with_permissive_policy(_HeldKeyRemovingSandbox()), FAKE_CONFORMANCE_CONFIG)


async def test_a_held_key_s_refusal_with_another_text_is_caught() -> None:
    with pytest.raises(
        AssertionError, match="the refusal of remove_workspace while a row holds the key does not carry"
    ):
        await check_remove_workspace(with_permissive_policy(_OtherHolderSandbox()), FAKE_CONFORMANCE_CONFIG)


async def test_a_remove_workspace_that_keeps_the_key_s_disks_is_caught() -> None:
    with pytest.raises(AssertionError, match="remove_workspace left the key's disk"):
        await check_remove_workspace(with_permissive_policy(_DiskKeepingSandbox()), FAKE_CONFORMANCE_CONFIG)


@pytest.mark.parametrize(
    ("kept", "reads"),
    [
        (["network"], r"a wake with \['network'\] did not apply the new spec"),
        (["cpu", "memory_mb"], r"a wake with \['cpu', 'memory_mb'\] did not apply the new spec"),
        (
            ["image", "prepared_environment"],
            r"a wake with \['image', 'prepared_environment'\] did not apply the new spec",
        ),
    ],
)
async def test_a_wake_that_keeps_a_facet_of_the_old_spec_is_caught(kept: list[str], reads: str) -> None:
    sandbox = with_permissive_policy(_OldSpecWakingSandbox(kept, reject_caps=False))
    with pytest.raises(AssertionError, match=reads):
        await check_a_wake_applies_each_facet_of_the_new_spec(sandbox, fake_config(sandbox))


async def test_a_wake_that_takes_a_facet_the_provider_does_not_offer_is_caught() -> None:
    sandbox = with_permissive_policy(FakeSandbox(reject_caps=False))
    with pytest.raises(AssertionError, match=r"a wake with \['cpu', 'memory_mb'\] was not refused"):
        await check_a_wake_applies_each_facet_of_the_new_spec(sandbox, fake_config(FakeSandbox()))


async def test_a_refused_wake_that_drops_its_row_is_caught() -> None:
    sandbox = with_permissive_policy(RowDroppingSandbox())
    with pytest.raises(AssertionError, match=r"a wake with \['cpu', 'memory_mb'\] that was refused did not leave"):
        await check_a_wake_applies_each_facet_of_the_new_spec(sandbox, fake_config(sandbox))
