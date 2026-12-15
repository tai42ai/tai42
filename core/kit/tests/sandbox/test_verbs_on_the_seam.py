"""The verbs on a row over a provider's seam: which computes and disks each ends, and what a read reports."""

from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest
from tai42_contract.sandbox import (
    SandboxDurability,
    SandboxEphemeralSleepError,
    SandboxError,
    SandboxResourceReading,
    SandboxVerbNotSupportedError,
    SandboxWorkspaceHeldBySessionError,
)

from tai42_kit.sandbox import ListedEnvironment, ManagedSandbox, ProviderRef
from tai42_kit.sandbox.claims import Claim
from tai42_kit.sandbox.conformance_harness import with_permissive_policy
from tai42_kit.sandbox.ledger import SessionLedger, SessionRow

from .ledger_cases import _as_running, _asleep, _creating
from .seam_provider import BareSandbox, DeclaringSandbox, listed


async def _row_of(sandbox: ManagedSandbox, row: SessionRow) -> SessionRow | None:
    return await sandbox.session_ledger.read_row(row.id)


def _ledger(sandbox: ManagedSandbox) -> SessionLedger:
    return with_permissive_policy(sandbox).session_ledger


async def _running(ledger: SessionLedger, key: str, *, durability: SandboxDurability = "persistent") -> SessionRow:
    """A ``running`` row of ``key`` that records the compute ``own``."""
    claim = Claim.new(60)
    row = await _creating(ledger, key, claim, durability=durability)
    assert await ledger.write_running(
        replace(_as_running(row), provider_ref={"id": "own"}), claim, updated_at=ledger.stamp()
    )
    running = await ledger.read_row(row.id)
    assert running is not None
    return running


async def test_a_sleep_ends_the_compute_its_row_records_and_keeps_the_disks() -> None:
    sandbox = DeclaringSandbox(
        [listed("own"), listed("leftover"), listed("other", key="ws-2"), ListedEnvironment(cache_key="sha256:abc")]
    )
    row = await _running(_ledger(sandbox), "ws-1")

    await sandbox.sleep_session(row.id)

    assert sandbox.acts == [("destroy", "own")]
    slept = await _row_of(sandbox, row)
    assert slept is not None
    assert (slept.state, slept.state_cause) == ("asleep", "sleep")


async def test_a_sleep_of_an_ephemeral_session_is_refused_and_ends_nothing() -> None:
    sandbox = DeclaringSandbox([listed("own")])
    row = await _running(_ledger(sandbox), "ws-1", durability="ephemeral")

    with pytest.raises(SandboxEphemeralSleepError):
        await sandbox.sleep_session(row.id)

    assert sandbox.acts == []
    assert await _row_of(sandbox, row) == row


@pytest.mark.parametrize(
    ("failure", "raised"),
    [(OSError("the runtime does not answer"), SandboxError), (asyncio.CancelledError(), asyncio.CancelledError)],
)
async def test_a_sleep_whose_compute_does_not_end_leaves_the_row_running(
    failure: BaseException, raised: type[BaseException]
) -> None:
    class _Failing(DeclaringSandbox):
        async def _destroy_compute(self, provider_ref: ProviderRef) -> bool:
            raise failure

    sandbox = _Failing([listed("own")])
    row = await _running(_ledger(sandbox), "ws-1")

    with pytest.raises(raised):
        await sandbox.sleep_session(row.id)

    assert await sandbox.session_ledger.read_workspace_row("ws-1") == row


async def test_a_destroy_ends_the_compute_then_removes_the_disks() -> None:
    sandbox = DeclaringSandbox([listed("own")])
    row = await _running(_ledger(sandbox), "ws-1")

    await sandbox.destroy_session(row.id)

    assert sandbox.acts == [("destroy", "own"), ("remove disks", "ws-1")]
    assert await _row_of(sandbox, row) is None


@pytest.mark.parametrize(("durability", "remove_workspace"), [("persistent", False), ("ephemeral", True)])
async def test_a_destroy_with_no_disk_to_remove_ends_the_compute_alone(
    durability: SandboxDurability, remove_workspace: bool
) -> None:
    sandbox = BareSandbox([listed("own")])
    row = await _running(_ledger(sandbox), "ws-1", durability=durability)

    await sandbox.destroy_session(row.id, remove_workspace=remove_workspace)

    assert sandbox.acts == [("destroy", "own")]
    assert await _row_of(sandbox, row) is None


async def test_a_destroy_with_disks_a_provider_cannot_remove_is_refused_before_anything_ends() -> None:
    sandbox = BareSandbox([listed("own")])
    row = await _running(_ledger(sandbox), "ws-1")

    with pytest.raises(SandboxVerbNotSupportedError, match=r"^remove_workspace: not supported by BareSandbox$"):
        await sandbox.destroy_session(row.id)

    assert sandbox.acts == []
    assert await sandbox.session_ledger.read_workspace_row("ws-1") == row


async def test_the_removal_of_a_workspace_a_row_holds_names_the_row() -> None:
    sandbox = DeclaringSandbox()
    row = await _running(_ledger(sandbox), "ws-1")

    with pytest.raises(SandboxWorkspaceHeldBySessionError) as refused:
        await sandbox.remove_workspace("ws-1")

    assert refused.value.session_id == row.id
    assert sandbox.acts == []


async def test_the_removal_of_a_workspace_no_row_holds_removes_its_disks() -> None:
    sandbox = with_permissive_policy(DeclaringSandbox())

    await sandbox.remove_workspace("ws-1")

    assert sandbox.acts == [("remove disks", "ws-1")]


async def test_a_session_s_info_reports_its_own_compute_s_caps() -> None:
    class _Describing(DeclaringSandbox):
        async def _describe_compute(
            self, provider_ref: ProviderRef
        ) -> tuple[SandboxResourceReading, SandboxResourceReading]:
            assert provider_ref == row.provider_ref
            return SandboxResourceReading(value=2), SandboxResourceReading(value=512)

    sandbox = _Describing()
    row = await _running(_ledger(sandbox), "ws-1")
    sandbox.objects = [listed("leftover"), listed("own", row_id=row.id), ListedEnvironment(cache_key="sha256:abc")]

    for info in (await sandbox.session_info(row.id), *await sandbox.list_sessions()):
        assert info.cpu is not None
        assert info.memory is not None
        assert (info.cpu.value, info.memory.value) == (2, 512)


async def test_a_compute_a_provider_cannot_read_fails_each_read_naming_the_row() -> None:
    class _Unreadable(DeclaringSandbox):
        async def _describe_compute(
            self, provider_ref: ProviderRef
        ) -> tuple[SandboxResourceReading, SandboxResourceReading]:
            raise KeyError("container")

    sandbox = _Unreadable()
    row = await _running(_ledger(sandbox), "ws-1")

    for read in (sandbox.session_info(row.id), sandbox.list_sessions(), sandbox.get_session(row.id)):
        with pytest.raises(SandboxError, match=f"^the compute the row {row.id} records could not be reached: "):
            await read


async def test_a_session_with_no_compute_standing_reports_why_it_has_no_caps() -> None:
    sandbox = DeclaringSandbox([listed("leftover")])
    row = await _asleep(_ledger(sandbox), "ws-1")

    info = await sandbox.session_info(row.id)

    assert info.cpu is not None
    assert (info.cpu.value, info.cpu.reason) == (None, "no compute of the session stands")
    assert info.memory == info.cpu
