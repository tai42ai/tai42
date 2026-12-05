"""The ledger checks have teeth: each FAILS loudly against a provider that breaks exactly the
ledger or recovery property it certifies.

These drive the checks of :mod:`tai42_kit.sandbox.conformance_ledger` against deliberately
non-conformant fakes: one whose destroy of a listed object drops its key's kept disks, one whose
second worker does not list a row, reads it wrongly or still finds a destroyed one, one whose walk
does nothing, logs nothing of what it did or ends a live compute, one whose listing drops a
recovered row's cause.
"""

from __future__ import annotations

from typing import Any

import pytest
from tai42_contract.sandbox import SandboxSessionInfo, SandboxSessionNotFoundError

from tai42_kit.sandbox import KitSandboxSession, LabelledObject, ManagedSandboxSession
from tai42_kit.sandbox.conformance_harness import with_permissive_policy
from tai42_kit.sandbox.conformance_ledger import (
    check_durable_ledger,
    check_recovery_destroys_a_compute_with_no_row,
    check_recovery_keeps_the_disks_of_a_compute_with_no_row,
    check_recovery_leaves_a_live_compute_alone,
    check_recovery_recovers_a_lost_compute,
    check_recovery_removes_a_lapsed_creating_row,
    end_listed_objects,
)

from .fakes import FAKE_CONFORMANCE_CONFIG, CauseDroppingSandbox, FakeSandbox, fake_config


class _DiskDroppingSandbox(FakeSandbox):
    """A provider whose destroy of a listed object removes its key's kept disks with it."""

    async def _destroy_labelled_object(self, obj: LabelledObject) -> bool:
        removed = await super()._destroy_labelled_object(obj)
        await self._remove_workspace_disks(obj.workspace_key)
        return removed


async def test_a_walk_s_destroy_of_a_compute_with_no_row_that_drops_its_disks_is_caught() -> None:
    with pytest.raises(AssertionError, match="did not keep its disks"):
        await check_recovery_keeps_the_disks_of_a_compute_with_no_row(
            with_permissive_policy(_DiskDroppingSandbox()), FAKE_CONFORMANCE_CONFIG
        )


class _UnlistingSandbox(FakeSandbox):
    """A provider whose ``list_sessions`` lists no row."""

    async def list_sessions(self) -> list[SandboxSessionInfo]:
        return []


class _HeldOnlyInfoSandbox(FakeSandbox):
    """A provider whose info of a session it does not hold reads the row asleep."""

    async def session_info(self, session_id: str, *, runtime: ManagedSandboxSession | None) -> SandboxSessionInfo:
        info = await super().session_info(session_id, runtime=runtime)
        return info if runtime is not None else info.model_copy(update={"state": "asleep"})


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


class _IdleWalkSandbox(FakeSandbox):
    """A provider whose walk acts on nothing."""

    async def recover_orphans(self) -> list[str]:
        return []


class _UnloggedWalkSandbox(FakeSandbox):
    """A provider whose walk acts and logs none of its acts."""

    async def recover_orphans(self) -> list[str]:
        await super().recover_orphans()
        return []


class _LiveEndingWalkSandbox(FakeSandbox):
    """A provider whose walk ends every listed compute, a live one too, and logs each end."""

    async def recover_orphans(self) -> list[str]:
        acts = await super().recover_orphans()
        for obj in await self._list_labelled_objects():
            await self._destroy_labelled_object(obj)
            acts.append(f"ended the compute of workspace {obj.workspace_key}")
        return acts


async def test_a_row_a_second_worker_does_not_list_is_caught() -> None:
    sandbox = _UnlistingSandbox()
    with pytest.raises(AssertionError, match="a second worker on the ledger did not see the row"):
        await check_durable_ledger(with_permissive_policy(sandbox), fake_config(sandbox))


async def test_a_reader_s_handle_that_does_not_read_the_row_is_caught() -> None:
    sandbox = _HeldOnlyInfoSandbox()
    with pytest.raises(AssertionError, match="a reader's handle did not read the row"):
        await check_durable_ledger(with_permissive_policy(sandbox), fake_config(sandbox))


async def test_a_destroyed_row_a_second_worker_still_finds_is_caught() -> None:
    sandbox = _RememberingSandbox()
    with pytest.raises(AssertionError, match="a destroyed session's row was still in the ledger"):
        await check_durable_ledger(with_permissive_policy(sandbox), fake_config(sandbox))


async def test_the_end_of_the_compute_of_a_gone_row_is_refused() -> None:
    with pytest.raises(SandboxSessionNotFoundError, match="sbx-gone"):
        await end_listed_objects(with_permissive_policy(FakeSandbox()), "sbx-gone")


async def test_a_walk_that_does_not_recover_a_lost_compute_is_caught() -> None:
    with pytest.raises(AssertionError, match="a persistent running row with no object was not recovered asleep"):
        await check_recovery_recovers_a_lost_compute(
            with_permissive_policy(_IdleWalkSandbox()), FAKE_CONFORMANCE_CONFIG
        )


async def test_a_walk_that_does_not_log_its_recovery_is_caught() -> None:
    with pytest.raises(AssertionError, match="the walk did not log its act on workspace conf-lost-p"):
        await check_recovery_recovers_a_lost_compute(
            with_permissive_policy(_UnloggedWalkSandbox()), FAKE_CONFORMANCE_CONFIG
        )


async def test_a_listing_without_the_recovered_row_s_cause_is_caught() -> None:
    with pytest.raises(AssertionError, match="list_sessions does not carry the recovered row's state_cause"):
        await check_recovery_recovers_a_lost_compute(
            with_permissive_policy(CauseDroppingSandbox()), FAKE_CONFORMANCE_CONFIG
        )


async def test_a_walk_that_leaves_a_compute_with_no_row_is_caught() -> None:
    with pytest.raises(AssertionError, match="an object with no row was not destroyed"):
        await check_recovery_destroys_a_compute_with_no_row(
            with_permissive_policy(_IdleWalkSandbox()), FAKE_CONFORMANCE_CONFIG
        )


async def test_a_walk_that_does_not_log_the_destroy_of_a_compute_with_no_row_is_caught() -> None:
    with pytest.raises(AssertionError, match="the walk did not log the destroy of the object with no row"):
        await check_recovery_destroys_a_compute_with_no_row(
            with_permissive_policy(_UnloggedWalkSandbox()), FAKE_CONFORMANCE_CONFIG
        )


async def test_a_walk_that_leaves_a_lapsed_creating_row_is_caught() -> None:
    with pytest.raises(AssertionError, match="a creating row whose claim lapsed was not removed"):
        await check_recovery_removes_a_lapsed_creating_row(
            with_permissive_policy(_IdleWalkSandbox()), FAKE_CONFORMANCE_CONFIG
        )


async def test_a_walk_that_does_not_log_the_removal_of_a_lapsed_creating_row_is_caught() -> None:
    with pytest.raises(AssertionError, match="the walk did not log the removal of the lapsed creating row"):
        await check_recovery_removes_a_lapsed_creating_row(
            with_permissive_policy(_UnloggedWalkSandbox()), FAKE_CONFORMANCE_CONFIG
        )


async def test_a_walk_that_ends_a_live_compute_is_caught() -> None:
    with pytest.raises(AssertionError, match="the walk acted on the live session of workspace conf-live-p"):
        await check_recovery_leaves_a_live_compute_alone(
            with_permissive_policy(_LiveEndingWalkSandbox()), FAKE_CONFORMANCE_CONFIG
        )
