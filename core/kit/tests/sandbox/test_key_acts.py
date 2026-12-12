"""An act under a key's hold: its work's failure ends in the take's abort, and stays visible."""

from __future__ import annotations

import asyncio

import pytest
from tai42_contract.sandbox import SandboxError, SandboxSessionSpec

from tai42_kit.sandbox.claims import Hold, HoldKind, new_token
from tai42_kit.sandbox.conformance_harness import with_permissive_policy
from tai42_kit.sandbox.key_acts import act_under_take
from tai42_kit.time_testing import wait_reached

from .fakes import FakeSandbox
from .slowed_call import slowed_call


async def test_a_cancellation_during_the_abort_carries_the_work_s_error() -> None:
    sandbox = FakeSandbox()
    ledger = sandbox.session_ledger
    taken = await ledger.take("aborted", Hold(HoldKind.ACT, new_token()), timeout_ms=60_000, row=None, over=())

    async def failing_work() -> None:
        raise SandboxError("the primitive failed")

    with pytest.MonkeyPatch.context() as patch:
        aborting = slowed_call(patch, ledger, "abort")
        act = asyncio.create_task(
            act_under_take(
                ledger, "aborted", taken, failing_work, timeout_seconds=60, what="the act", row_id="", mode="keep"
            )
        )
        await wait_reached(aborting, "the act's abort")
        act.cancel()
        with pytest.raises(asyncio.CancelledError) as raised:
            await act

    assert any("the primitive failed" in note for note in raised.value.__notes__)
    assert await ledger.read_hold("aborted") is None


async def test_a_cancellation_during_the_release_finishes_the_release_then_is_raised() -> None:
    sandbox = FakeSandbox()
    ledger = sandbox.session_ledger
    taken = await ledger.take("released", Hold(HoldKind.ACT, new_token()), timeout_ms=60_000, row=None, over=())

    async def work() -> str:
        return "done"

    with pytest.MonkeyPatch.context() as patch:
        releasing = slowed_call(patch, ledger, "release")
        act = asyncio.create_task(
            act_under_take(ledger, "released", taken, work, timeout_seconds=60, what="the act", row_id="", mode="keep")
        )
        await wait_reached(releasing, "the act's release")
        act.cancel()
        with pytest.raises(asyncio.CancelledError):
            await act

    assert await ledger.read_hold("released") is None


async def test_a_release_writes_the_fields_of_the_work_s_result() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    session = await sandbox.create_session(
        SandboxSessionSpec(image="img", workspace_key="written", durability="ephemeral", ttl_seconds=60)
    )
    ledger = sandbox.session_ledger
    row = await ledger.read_row(session.id)
    assert row is not None
    taken = await ledger.take("written", Hold(HoldKind.ACT, new_token()), timeout_ms=60_000, row=row, over=())

    async def work() -> str:
        return "/made/by/the/work"

    made = await act_under_take(
        ledger,
        "written",
        taken,
        work,
        timeout_seconds=60,
        what="the act",
        row_id=row.id,
        mode="write",
        fields=lambda path: {"workspace_path": path},
    )

    assert made == "/made/by/the/work"
    stored, held = await ledger.read_key("written")
    assert stored is not None
    assert (stored.workspace_path, held) == ("/made/by/the/work", None)
