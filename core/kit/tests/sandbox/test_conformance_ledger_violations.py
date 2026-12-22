"""The ledger checks have teeth: each FAILS loudly against a provider that breaks exactly the
ledger or recovery property it certifies.

These drive the checks of :mod:`tai42_kit.sandbox.conformance_ledger` against deliberately
non-conformant fakes: one whose end of a compute drops its key's kept disks, one that empties the
disks that stand or fails on them, one that lists a compute with the wrong durability, one whose
second worker does not list a row, reads it wrongly, moves no TTL or still finds a destroyed one, one
whose recovery does nothing, logs nothing of what it did, ends a live compute, a create under way or an
environment in use, one whose listing drops a recovered row's cause.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Any, ClassVar

import pytest
from tai42_contract.sandbox import (
    SandboxDisk,
    SandboxDurability,
    SandboxError,
    SandboxSessionInfo,
    SandboxSessionNotFoundError,
    SandboxSessionSpec,
)

from tai42_kit.sandbox import (
    KitSandboxSession,
    ListedCompute,
    ManagedSandbox,
    ProviderObject,
    ProviderRef,
    SandboxConformanceConfig,
)
from tai42_kit.sandbox.conformance_harness import with_permissive_policy
from tai42_kit.sandbox.conformance_ledger import (
    check_creating_claim_renewed_through_a_slow_create,
    check_one_ledger_across_workers,
    check_recovery_destroys_a_compute_with_no_row,
    check_recovery_keeps_the_disks_of_a_compute_with_no_row,
    check_recovery_leaves_a_live_compute_alone,
    check_recovery_leaves_an_environment_prepared_since_it_read_the_rows,
    check_recovery_leaves_what_came_up_since_it_read_the_rows,
    check_recovery_removes_a_lapsed_creating_row,
    check_recovery_removes_a_lost_ephemeral_session,
    check_recovery_removes_an_environment_no_prepare_holds,
    check_recovery_sleeps_a_lost_persistent_session,
    end_listed_objects,
)
from tai42_kit.time_testing import in_virtual_time

from .broken_fakes import (
    CreateEndingRecoverySandbox,
    IdleRecoverySandbox,
    LiveEndingRecoverySandbox,
    UnloggedRecoverySandbox,
)
from .fakes import CauseDroppingSandbox, FakeSandbox, fake_config

type _Check = Callable[[ManagedSandbox, SandboxConformanceConfig], Awaitable[None]]


async def _drive(check: _Check, sandbox: FakeSandbox) -> None:
    await check(with_permissive_policy(sandbox), fake_config(sandbox))


class _DiskDroppingSandbox(FakeSandbox):
    """A provider whose end of a compute removes its key's kept disks with it."""

    async def _destroy_compute(self, provider_ref: ProviderRef) -> bool:
        listed = self.objects.get(str(provider_ref["id"]))
        ended = await super()._destroy_compute(provider_ref)
        if listed is not None:
            await self._remove_disks(listed.workspace_key)
        return ended


async def test_a_recovery_s_end_of_a_compute_with_no_row_that_drops_its_disks_is_caught() -> None:
    with pytest.raises(AssertionError, match="did not keep its disks"):
        await _drive(check_recovery_keeps_the_disks_of_a_compute_with_no_row, _DiskDroppingSandbox())


class _StandingDisksEmptyingSandbox(FakeSandbox):
    """A provider whose read never finds the disk ``emptied``, so its make lays an empty one over one that stands."""

    emptied: ClassVar[SandboxDisk] = "workspace"

    async def _disk_stands(self, workspace_key: str, disk: SandboxDisk) -> bool:
        return disk != self.emptied and await super()._disk_stands(workspace_key, disk)

    async def _make_disk(self, workspace_key: str, disk: SandboxDisk, spec: SandboxSessionSpec) -> bool:
        self._disk_maps(disk)[workspace_key] = {}
        return True


class _StandingHomeEmptyingSandbox(_StandingDisksEmptyingSandbox):
    emptied: ClassVar[SandboxDisk] = "home"


@pytest.mark.parametrize("sandbox", [_StandingDisksEmptyingSandbox(), _StandingHomeEmptyingSandbox()])
async def test_a_first_create_that_empties_the_disks_that_stand_is_caught(sandbox: FakeSandbox) -> None:
    with pytest.raises(AssertionError, match="did not keep its disks"):
        await _drive(check_recovery_keeps_the_disks_of_a_compute_with_no_row, sandbox)


class _StandingDisksRefusingSandbox(FakeSandbox):
    """A provider that fails where a disk it is asked to make stands."""

    async def _disk_stands(self, workspace_key: str, disk: SandboxDisk) -> bool:
        if await super()._disk_stands(workspace_key, disk):
            raise SandboxError("the disks are there already")
        return False


async def test_a_first_create_that_fails_on_the_disks_that_stand_fails_the_check_with_its_failure() -> None:
    with pytest.raises(SandboxError, match=r"^the disks are there already$"):
        await _drive(check_recovery_keeps_the_disks_of_a_compute_with_no_row, _StandingDisksRefusingSandbox())


class _OneDurabilityListingSandbox(FakeSandbox):
    """A provider that lists every compute with the durability ``listed``."""

    listed: ClassVar[SandboxDurability] = "persistent"

    async def _list_objects(self) -> list[ProviderObject]:
        return [
            replace(obj, durability=self.listed) if isinstance(obj, ListedCompute) else obj
            for obj in await super()._list_objects()
        ]


class _EphemeralListingSandbox(_OneDurabilityListingSandbox):
    listed: ClassVar[SandboxDurability] = "ephemeral"


@pytest.mark.parametrize(
    ("sandbox", "durability"),
    [(_OneDurabilityListingSandbox(), "ephemeral"), (_EphemeralListingSandbox(), "persistent")],
)
async def test_a_compute_listed_with_the_other_durability_is_caught(sandbox: FakeSandbox, durability: str) -> None:
    with pytest.raises(AssertionError, match=f"^the compute of the {durability} session .* is listed as "):
        await _drive(check_recovery_leaves_a_live_compute_alone, sandbox)


class _UnlistingSandbox(FakeSandbox):
    """A provider whose ``list_sessions`` lists no row."""

    async def list_sessions(self) -> list[SandboxSessionInfo]:
        return []


class _CreatorOnlySandbox(FakeSandbox):
    """A provider whose worker moves the TTL of its own sessions alone."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._created: set[str] = set()

    async def create_session(self, spec: SandboxSessionSpec) -> KitSandboxSession:
        session = await super().create_session(spec)
        self._created.add(session.id)
        return session

    async def touch_session(self, session_id: str) -> None:
        if session_id in self._created:
            await super().touch_session(session_id)


class _CreatorOnlyInfoSandbox(_CreatorOnlySandbox):
    """One whose info of another worker's session reads the row ``asleep``."""

    async def session_info(self, session_id: str) -> SandboxSessionInfo:
        info = await super().session_info(session_id)
        return info if session_id in self._created else info.model_copy(update={"state": "asleep"})


class _RememberingSandbox(FakeSandbox):
    """A provider whose ``get_session`` still answers a session it once answered after its row is gone."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._answered: dict[str, KitSandboxSession] = {}

    async def get_session(self, session_id: str) -> KitSandboxSession:
        try:
            session = await super().get_session(session_id)
        except SandboxSessionNotFoundError:
            if session_id in self._answered:
                return self._answered[session_id]
            raise
        self._answered[session_id] = session
        return session


class _EnvironmentRemovingRecoverySandbox(FakeSandbox):
    """A provider whose recovery removes every prepared environment, one in use too."""

    async def recover_orphans(self) -> list[str]:
        acts = await super().recover_orphans()
        for cache_key in list(self.prepared):
            await self._remove_environment(cache_key)
            acts.append(f"removed the prepared environment {cache_key}")
        return acts


async def test_a_row_a_second_worker_does_not_list_is_caught() -> None:
    with pytest.raises(AssertionError, match="a second worker on the ledger did not see the row"):
        await _drive(check_one_ledger_across_workers, _UnlistingSandbox())


async def test_a_second_worker_s_handle_that_does_not_read_the_row_is_caught() -> None:
    with pytest.raises(AssertionError, match="a second worker's handle did not read the row"):
        await _drive(check_one_ledger_across_workers, _CreatorOnlyInfoSandbox())


async def test_a_second_worker_s_touch_that_moves_nothing_is_caught() -> None:
    with pytest.raises(AssertionError, match="a second worker's touch did not move the session's expires_at"):
        await _drive(check_one_ledger_across_workers, _CreatorOnlySandbox())


async def test_a_destroyed_row_a_second_worker_still_finds_is_caught() -> None:
    with pytest.raises(AssertionError, match="a destroyed session's row was still in the ledger"):
        await _drive(check_one_ledger_across_workers, _RememberingSandbox())


async def test_the_end_of_the_compute_of_a_gone_row_is_refused() -> None:
    with pytest.raises(SandboxSessionNotFoundError, match="sbx-gone"):
        await end_listed_objects(with_permissive_policy(FakeSandbox()), "sbx-gone")


@in_virtual_time
async def test_a_recovery_that_ends_a_slow_create_is_caught() -> None:
    with pytest.raises(AssertionError, match="a recovery acted on a create in flight"):
        await _drive(check_creating_claim_renewed_through_a_slow_create, CreateEndingRecoverySandbox())


@pytest.mark.parametrize(
    ("check", "left"),
    [
        (check_recovery_removes_a_lost_ephemeral_session, "an ephemeral running row with no object was not removed"),
        (
            check_recovery_sleeps_a_lost_persistent_session,
            "a persistent running row with no object was not recovered asleep",
        ),
        (
            check_recovery_destroys_a_compute_with_no_row,
            "the recovery over a compute with no row left a compute standing on workspace conf-rowless",
        ),
        (check_recovery_removes_a_lapsed_creating_row, "a creating row whose claim lapsed was not removed"),
        (check_recovery_removes_an_environment_no_prepare_holds, "an environment with no row was not removed"),
    ],
)
async def test_a_recovery_that_does_not_act_on_its_case_is_caught(check: _Check, left: str) -> None:
    with pytest.raises(AssertionError, match=left):
        await _drive(check, IdleRecoverySandbox())


@pytest.mark.parametrize(
    ("check", "name"),
    [
        (check_recovery_removes_a_lost_ephemeral_session, "conf-lost-e"),
        (check_recovery_sleeps_a_lost_persistent_session, "conf-lost-p"),
        (check_recovery_destroys_a_compute_with_no_row, "conf-rowless"),
        (check_recovery_removes_a_lapsed_creating_row, "conf-lapsed"),
        (check_recovery_removes_an_environment_no_prepare_holds, "sha256:"),
    ],
)
async def test_a_recovery_that_does_not_log_its_act_is_caught(check: _Check, name: str) -> None:
    with pytest.raises(AssertionError, match=f"the recovery did not log its act on {name}"):
        await _drive(check, UnloggedRecoverySandbox())


async def test_a_listing_without_the_recovered_row_s_cause_is_caught() -> None:
    with pytest.raises(AssertionError, match="list_sessions does not carry the recovered row's state_cause"):
        await _drive(check_recovery_sleeps_a_lost_persistent_session, CauseDroppingSandbox())


async def test_a_recovery_that_ends_a_live_compute_is_caught() -> None:
    with pytest.raises(AssertionError, match="the recovery acted on the live session of workspace conf-live-e"):
        await _drive(check_recovery_leaves_a_live_compute_alone, LiveEndingRecoverySandbox())


async def test_a_recovery_that_ends_a_compute_created_since_it_read_the_rows_is_caught() -> None:
    with pytest.raises(AssertionError, match="the recovery ended a compute whose row appeared after it read the rows"):
        await _drive(check_recovery_leaves_what_came_up_since_it_read_the_rows, LiveEndingRecoverySandbox())


async def test_a_recovery_that_removes_an_environment_prepared_since_it_read_the_rows_is_caught() -> None:
    with pytest.raises(AssertionError, match="the recovery removed an environment whose row appeared after"):
        await _drive(
            check_recovery_leaves_an_environment_prepared_since_it_read_the_rows, _EnvironmentRemovingRecoverySandbox()
        )
