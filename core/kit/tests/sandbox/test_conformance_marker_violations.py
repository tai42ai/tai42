"""The disk-marker checks have teeth: each FAILS loudly against a provider that breaks exactly the
marker property it certifies.

These drive the checks of :mod:`tai42_kit.sandbox.conformance_markers` against deliberately
non-conformant fakes: one that marks one disk of the two, answers every marker read as the
session's own, drops the row or the record of a create it refuses, makes a disk that does not
stand, or marks its disks before its first create came up.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from typing import ClassVar

import pytest
from tai42_contract.sandbox import (
    SESSION_MARKER_NAME,
    ExecResult,
    SandboxDisk,
    SandboxDiskLostError,
    SandboxSessionSpec,
)

from tai42_kit.sandbox import (
    ClaimRenewal,
    KitSandboxSession,
    ManagedSandbox,
    ProviderRef,
    ReadyEnvironment,
    SandboxConformanceConfig,
)
from tai42_kit.sandbox.conformance_harness import with_permissive_policy
from tai42_kit.sandbox.conformance_markers import (
    check_a_first_create_stopped_before_its_markers,
    check_a_wake_over_lost_disks,
    check_an_adoption_of_lost_disks,
    check_creates_over_removed_disks,
    check_the_first_create_marks_both_disks,
)
from tai42_kit.sandbox.disk_marker import disk_marker_paths, marker_read_command
from tai42_kit.sandbox.ledger import SessionRow

from .broken_fakes import RowDroppingSandbox
from .fakes import FakeSandbox, FakeSandboxSession, fake_config


class _HomeUnmarkedSession(FakeSandboxSession):
    """A session whose marker write leaves the home unmarked."""

    def _run_marker_command(self, cmd: list[str]) -> ExecResult | None:
        result = super()._run_marker_command(cmd)
        self._home.pop(SESSION_MARKER_NAME, None)
        return result


class _HomeUnmarkedSandbox(FakeSandbox):
    session_cls: ClassVar[type[FakeSandboxSession]] = _HomeUnmarkedSession


class _TrustingSession(FakeSandboxSession):
    """A session whose marker read answers the session's own key on each disk."""

    def _run_marker_command(self, cmd: list[str]) -> ExecResult | None:
        paths = disk_marker_paths(workspace_path=self.workspace_path, home_path=self.home_path)
        if cmd == marker_read_command(paths):
            return ExecResult(exit_code=0, stdout=f"{self.workspace_key}\n" * 2, stderr="")
        return super()._run_marker_command(cmd)


class _TrustingSandbox(FakeSandbox):
    session_cls: ClassVar[type[FakeSandboxSession]] = _TrustingSession


class _RecordDroppingSandbox(FakeSandbox):
    """A provider that drops the record of the kept disks a create is refused over."""

    async def create_session(self, spec: SandboxSessionSpec) -> KitSandboxSession:
        try:
            return await super().create_session(spec)
        except SandboxDiskLostError:
            await self.session_ledger.clear_kept_disks(str(spec.workspace_key))
            raise


class _DiskMakingSandbox(FakeSandbox):
    """A provider whose compute makes a disk that does not stand."""

    async def _create_compute(
        self,
        row: SessionRow,
        spec: SandboxSessionSpec,
        way_host_addresses: Sequence[str],
        environment: ReadyEnvironment | None,
        renew: ClaimRenewal,
    ) -> ProviderRef:
        if spec.durability == "persistent":
            await self._ensure_disks(row.workspace_key, spec)
        return await super()._create_compute(row, spec, way_host_addresses, environment, renew)


class _EarlyMarkingSandbox(FakeSandbox):
    """A provider that marks the disks as it makes them, before any compute came up over them."""

    async def _make_disk(self, workspace_key: str, disk: SandboxDisk, spec: SandboxSessionSpec) -> bool:
        made = await super()._make_disk(workspace_key, disk, spec)
        marker = f"/ws/{workspace_key}/{SESSION_MARKER_NAME}" if disk == "workspace" else SESSION_MARKER_NAME
        self._disk_maps(disk)[workspace_key][marker] = f"{workspace_key}\n".encode()
        return made


async def _drive(
    check: Callable[[ManagedSandbox, SandboxConformanceConfig], Awaitable[None]], sandbox: FakeSandbox
) -> None:
    await check(with_permissive_policy(sandbox), fake_config(sandbox))


async def test_a_first_create_that_leaves_a_disk_unmarked_is_caught() -> None:
    with pytest.raises(AssertionError, match="the first create left the home disk's marker reading None"):
        await _drive(check_the_first_create_marks_both_disks, _HomeUnmarkedSandbox())


async def test_a_wake_over_a_disk_whose_marker_is_not_its_own_is_caught() -> None:
    with pytest.raises(AssertionError, match="the wake over a workspace disk with no marker was not refused"):
        await _drive(check_a_wake_over_lost_disks, _TrustingSandbox())


async def test_an_adoption_of_a_disk_whose_marker_is_not_the_key_s_own_is_caught() -> None:
    with pytest.raises(AssertionError, match="the adoption over a workspace disk with no marker was not refused"):
        await _drive(check_an_adoption_of_lost_disks, _TrustingSandbox())


async def test_a_refused_wake_that_drops_its_row_is_caught() -> None:
    with pytest.raises(AssertionError, match="the wake over a workspace disk with no marker did not leave workspace"):
        await _drive(check_a_wake_over_lost_disks, RowDroppingSandbox())


async def test_a_refused_adoption_that_drops_the_record_of_the_disks_is_caught() -> None:
    with pytest.raises(AssertionError, match="the adoption over a workspace disk with no marker did not leave"):
        await _drive(check_an_adoption_of_lost_disks, _RecordDroppingSandbox())


async def test_a_compute_that_makes_a_removed_disk_is_caught() -> None:
    with pytest.raises(AssertionError, match="the wake over removed disks made a disk"):
        await _drive(check_creates_over_removed_disks, _DiskMakingSandbox())


async def test_a_create_over_disks_marked_before_their_first_create_came_up_is_caught() -> None:
    with pytest.raises(AssertionError, match="stopped before their markers was not refused"):
        await _drive(check_a_first_create_stopped_before_its_markers, _EarlyMarkingSandbox())
