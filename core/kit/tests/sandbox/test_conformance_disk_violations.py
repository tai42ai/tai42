"""The disk checks have teeth: each FAILS loudly against a provider that breaks exactly the
disk property it certifies.

These drive the checks of :mod:`tai42_kit.sandbox.conformance_disks` against deliberately
non-conformant fakes: one that lets a file verb reach the home disk, puts a home at a path of its
own or leaves it at its first one, keeps a slept session running
or its row's cause off the listing, drops what a slept session's disks hold, alters it or fails its
read, wakes a session with its old spec or on its first tier, takes a facet it does not offer or drops the row of a wake
it refuses, removes a held key's disks or refuses that with another text, or keeps a removed key's
disks.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any, ClassVar

import pytest
from tai42_contract.sandbox import (
    SESSION_MARKER_NAME,
    SandboxDisk,
    SandboxError,
    SandboxFileNotFoundError,
    SandboxSessionSpec,
    SandboxWorkspaceHeldBySessionError,
)

from tai42_kit.sandbox import ClaimRenewal, KitSandboxSession, ProviderRef, ReadyEnvironment
from tai42_kit.sandbox.conformance_disks import (
    check_a_wake_applies_each_facet_of_the_new_spec,
    check_remove_workspace,
    check_sleep_and_wake_with_the_new_spec,
    check_the_home_is_at_the_spec_s_home_path,
    check_the_home_is_served_by_no_file_verb,
)
from tai42_kit.sandbox.conformance_harness import with_permissive_policy
from tai42_kit.sandbox.ledger import SessionRow
from tai42_kit.sandbox.session import PathEntry

from .broken_fakes import NeverSleepingSandbox, RowDroppingSandbox
from .fake_network import NETWORK_PROBE
from .fakes import (
    FAKE_CONFORMANCE_CONFIG,
    AlteringFileSandbox,
    CauseDroppingSandbox,
    FakeSandbox,
    FakeSandboxSession,
    ReadFailingSandbox,
    fake_config,
    network_probe_config,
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

    async def _stat(self, path: str) -> PathEntry | None:
        if path == self.home_path:
            return PathEntry("directory", None)
        disk, name = self._on_disk(path)
        return PathEntry("file", None) if name in disk else await super()._stat(path)

    async def _get_file(self, path: str) -> bytes:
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
    """A provider whose removal of a key's disk keeps it."""

    async def _remove_disk(self, workspace_key: str, disk: SandboxDisk) -> None:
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


class _FirstSpecComputeSandbox(FakeSandbox):
    """A provider whose computes over a key keep the facets ``kept`` of its first compute's spec."""

    def __init__(self, kept: Sequence[str] = (), **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._kept = kept
        self._first: dict[str, SandboxSessionSpec] = {}

    async def _create_compute(
        self,
        row: SessionRow,
        spec: SandboxSessionSpec,
        way_host_addresses: Sequence[str],
        environment: ReadyEnvironment | None,
        renew: ClaimRenewal,
    ) -> ProviderRef:
        first = self._first.setdefault(row.workspace_key, spec)
        spec = spec.model_copy(update={name: getattr(first, name) for name in self._kept})
        return await super()._create_compute(row, spec, way_host_addresses, environment, renew)


class _OwnHomePathSandbox(FakeSandbox):
    """A provider that puts the home of every session of the durability ``at_its_own`` at a path of its own."""

    at_its_own: ClassVar[str] = "ephemeral"

    async def _create_compute(
        self,
        row: SessionRow,
        spec: SandboxSessionSpec,
        way_host_addresses: Sequence[str],
        environment: ReadyEnvironment | None,
        renew: ClaimRenewal,
    ) -> ProviderRef:
        if spec.durability == self.at_its_own:
            spec = spec.model_copy(update={"home_path": "/srv/elsewhere"})
        return await super()._create_compute(row, spec, way_host_addresses, environment, renew)


class _OwnPersistentHomePathSandbox(_OwnHomePathSandbox):
    at_its_own: ClassVar[str] = "persistent"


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


async def test_a_wake_refused_with_the_caps_refusal_the_config_states_passes() -> None:
    sandbox = with_permissive_policy(FakeSandbox(reject_caps=False, cap_refusal="the engine holds no cap"))
    config = fake_config(sandbox, cap_refusal="the engine holds no cap")
    await check_a_wake_applies_each_facet_of_the_new_spec(sandbox, config)


@pytest.mark.parametrize(
    ("answered", "failure"),
    [
        (None, r"a wake with \['cpu', 'memory_mb'\] was not refused"),
        ("another text", r"the refusal of a wake with \['cpu', 'memory_mb'\] does not carry the contract's text"),
    ],
)
async def test_a_wake_not_refused_with_the_caps_refusal_the_config_states_is_caught(
    answered: str | None, failure: str
) -> None:
    sandbox = with_permissive_policy(FakeSandbox(reject_caps=False, cap_refusal=answered))
    config = fake_config(sandbox, cap_refusal="the engine holds no cap")
    with pytest.raises(AssertionError, match=failure):
        await check_a_wake_applies_each_facet_of_the_new_spec(sandbox, config)


async def test_a_refused_wake_that_drops_its_row_is_caught() -> None:
    sandbox = with_permissive_policy(RowDroppingSandbox())
    with pytest.raises(AssertionError, match=r"a wake with \['cpu', 'memory_mb'\] that was refused did not leave"):
        await check_a_wake_applies_each_facet_of_the_new_spec(sandbox, fake_config(sandbox))


async def test_a_wake_whose_compute_stays_on_its_first_tier_is_caught() -> None:
    sandbox = with_permissive_policy(_FirstSpecComputeSandbox(["network"], reject_caps=False))
    config = network_probe_config(sandbox)
    public_host = re.escape(str(NETWORK_PROBE.public_host))
    with pytest.raises(
        AssertionError, match=f"^a session woken on the 'none' tier reached its public_host target {public_host}$"
    ):
        await check_a_wake_applies_each_facet_of_the_new_spec(sandbox, config)


async def test_a_wake_on_another_tier_is_not_probed_where_the_config_gives_no_network_probe() -> None:
    sandbox = with_permissive_policy(FakeSandbox(reject_caps=False))
    await check_a_wake_applies_each_facet_of_the_new_spec(sandbox, fake_config(sandbox))
    lines = [line for session in sandbox.sessions.values() for line in session.command_lines]
    assert [line for line in lines if line.startswith("probe-")] == []


@pytest.mark.parametrize(
    ("sandbox", "found"),
    [
        (_OwnHomePathSandbox(), "an ephemeral session is at /srv/elsewhere"),
        (_OwnPersistentHomePathSandbox(), "a persistent session is at /srv/elsewhere"),
        (_FirstSpecComputeSandbox(["home_path"]), "a session woken on another home_path is at /home/conf-home-path"),
    ],
    ids=["ephemeral", "persistent", "woken"],
)
async def test_a_home_that_is_not_at_its_spec_s_home_path_is_caught(sandbox: FakeSandbox, found: str) -> None:
    with pytest.raises(AssertionError, match=f"^the home of {found}, not at its spec's home_path "):
        await check_the_home_is_at_the_spec_s_home_path(with_permissive_policy(sandbox), fake_config(sandbox))


async def test_a_kept_home_that_is_not_at_the_wake_s_home_path_is_caught() -> None:
    sandbox = with_permissive_policy(_HomeDroppingSleepSandbox())
    with pytest.raises(AssertionError, match=r"^a wake on another home_path did not have the kept home there: "):
        await check_the_home_is_at_the_spec_s_home_path(sandbox, fake_config(sandbox))


async def test_the_home_path_of_a_provider_of_no_persistent_session_is_checked_on_an_ephemeral_one() -> None:
    sandbox = with_permissive_policy(FakeSandbox(supports_persistent=False))
    config = fake_config(sandbox, check_persistent_survives=False)
    await check_the_home_is_at_the_spec_s_home_path(sandbox, config)
    assert [spec.durability for spec in sandbox.created_specs] == ["ephemeral"]
