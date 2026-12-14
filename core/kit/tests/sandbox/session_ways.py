"""The ways a create finds its key: a new one, one whose disks an ended session left, and an asleep session's."""

from __future__ import annotations

from dataclasses import replace

from tai42_contract.sandbox import SandboxSessionSpec

from tai42_kit.sandbox.ledger import ActOutcome, CreateOutcome, SessionRow

from .fakes import FakeSandbox, session_spec

KEY = "the-key"
KEPT_FILE = "kept.txt"


def persistent_spec(**overrides: object) -> SandboxSessionSpec:
    """A spec of a persistent session on :data:`KEY`."""
    return session_spec(**{"workspace_key": KEY, "durability": "persistent", **overrides})


async def row_of(sandbox: FakeSandbox, key: str = KEY) -> SessionRow | None:
    """The row holding ``key``, its last write's instant aside."""
    row = await sandbox.session_ledger.read_workspace_row(key)
    return None if row is None else replace(row, updated_at=None)


async def kept_disks_recorded(sandbox: FakeSandbox, key: str = KEY) -> bool:
    """Whether the ledger holds ``key``'s kept-disks entry."""
    async with sandbox._store.client() as redis:
        return await redis.exists(sandbox._store.key("kept", key)) == 1


async def put_asleep(sandbox: FakeSandbox, session_id: str) -> None:
    """End the compute of the running row ``session_id`` and write the row asleep, its disks kept."""
    row = await sandbox.read_session(session_id)
    assert row.provider_ref is not None
    assert await sandbox._destroy_compute(row.provider_ref)
    written = await sandbox.session_ledger.write_asleep(session_id, cause="recovered", detail="its compute was gone")
    assert written is ActOutcome.WRITTEN


async def _end_keeping_disks(sandbox: FakeSandbox, session_id: str) -> None:
    row = await sandbox.read_session(session_id)
    assert row.provider_ref is not None
    assert await sandbox._destroy_compute(row.provider_ref)
    assert await sandbox.session_ledger.remove_ended(row, disks_removed=False) is ActOutcome.WRITTEN


async def arrange(sandbox: FakeSandbox, way: CreateOutcome) -> SessionRow | None:
    """Leave :data:`KEY` as a create of outcome ``way`` finds it; return the row it finds, if any.

    The acts and the specs recorded on the way are dropped.
    """
    if way is not CreateOutcome.FIRST:
        session = await sandbox.create_session(persistent_spec())
        await session.put_file(KEPT_FILE, b"kept")
        if way is CreateOutcome.WAKE:
            await put_asleep(sandbox, session.id)
        else:
            await _end_keeping_disks(sandbox, session.id)
    sandbox.acts.clear()
    sandbox.created_specs.clear()
    sandbox.created_rows.clear()
    return await row_of(sandbox)
