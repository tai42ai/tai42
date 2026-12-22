"""A persistent key's durable disks, made and removed one disk at a time through the provider's primitives."""

from __future__ import annotations

import asyncio
import functools
from collections.abc import Iterable
from typing import TYPE_CHECKING

from tai42_contract.sandbox import SANDBOX_DISKS, SandboxDisk, SandboxSessionSpec

from tai42_kit.utils.attempt_each import attempt_each
from tai42_kit.utils.uncancellable_wait import finish_after_failure

if TYPE_CHECKING:
    from tai42_kit.sandbox.base import ManagedSandbox


async def ensure_disks(sandbox: ManagedSandbox, workspace_key: str, spec: SandboxSessionSpec) -> None:
    """Make each durable disk of ``workspace_key`` that does not stand; those this call made go before it raises.

    A disk counts as this call's once its read found it absent, before its make, so a make cut
    midway is removed too; one another create made first is kept, as is every disk that stood.
    """
    await sandbox._ready_for_disks(spec)
    made: list[SandboxDisk] = []
    try:
        for disk in SANDBOX_DISKS:
            if await sandbox._disk_stands(workspace_key, disk):
                continue
            made.append(disk)
            if not await sandbox._make_disk(workspace_key, disk, spec):
                made.remove(disk)
    except (asyncio.CancelledError, Exception) as failed:
        await finish_after_failure(
            sandbox._remove_disks(workspace_key, made),
            failed,
            timeout_seconds=sandbox.sandbox_settings().create_timeout_seconds,
            what=f"the removal of the half-made disks of workspace {workspace_key}",
        )


async def remove_disks(sandbox: ManagedSandbox, workspace_key: str, disks: Iterable[SandboxDisk]) -> None:
    """Remove each of ``disks`` of ``workspace_key`` whatever the others' outcome.

    The first failed removal raises, the rest noted on it.
    """
    await attempt_each(functools.partial(sandbox._remove_disk, workspace_key, disk) for disk in disks)
