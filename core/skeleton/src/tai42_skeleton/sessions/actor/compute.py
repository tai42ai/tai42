"""The session's compute, read at its one home — the ledger row — and brought up, slept or ended by its holder.

A prepare or a create the contract refuses fails the step under the refused act's code, read by
the refusal's class; every other failure of either fails it under the command's code. The compute's
acts and the handle's acquisition are refused once the hold has ended. The exec handle is dropped here alone: at
a sleep, at an end and at the holder's stop.
"""

from __future__ import annotations

from typing import Literal

from tai42_contract.app import tai42_app
from tai42_contract.sandbox import (
    SandboxRefusedError,
    SandboxSessionInfo,
    SandboxSessionNotFoundError,
    SandboxSessionSpec,
)
from tai42_kit.sessions.live_cache import drop_handle, keep_handle, live_handle
from tai42_kit.utils.error_text import error_text

from tai42_skeleton.sessions.actor.held import HeldSession
from tai42_skeleton.sessions.kind_reads import KindDeclarationError, read_engine_hosts
from tai42_skeleton.sessions.way_hosts import WayHostsUnreadError, session_way_hosts

#: What a session's compute is: its ledger row's ``state``, or ``none`` with no row.
ComputeState = Literal["creating", "running", "asleep", "none"]


class StepFailedError(Exception):
    """A step of a command failed or was refused: ``code`` the session's failure code, the text its message."""

    def __init__(self, code: str, message: str) -> None:
        """Carry the failure's code and its text."""
        super().__init__(message)
        self.code = code
        self.message = message


async def ledger_info(sandbox_session_id: str | None) -> SandboxSessionInfo | None:
    """The ledger row of ``sandbox_session_id``, or ``None`` where it names none or the ledger holds none."""
    if sandbox_session_id is None:
        return None
    sandbox = tai42_app.sandboxes.require_sandbox()
    try:
        handle = await sandbox.get_session(sandbox_session_id)
        return await handle.info()
    except SandboxSessionNotFoundError:
        return None


async def compute_state(sandbox_session_id: str | None) -> ComputeState:
    """The compute's state at its one home."""
    info = await ledger_info(sandbox_session_id)
    return "none" if info is None else info.state


async def _ledger_state(sandbox_session_id: str) -> str | None:
    info = await ledger_info(sandbox_session_id)
    return None if info is None else info.state


async def running_handle(held: HeldSession) -> bool:
    """Whether the compute is up, the holder's handle set to it where it is; a row not ``running`` drops it."""
    held.require_hold()
    sandbox_session_id = held.record.sandbox_session_id
    if sandbox_session_id is None:
        held.sandbox = None
        return False
    handle = await live_handle(held.session_id, sandbox_session_id, _ledger_state)
    if handle is None and await _ledger_state(sandbox_session_id) == "running":
        handle = await tai42_app.sandboxes.require_sandbox().get_session(sandbox_session_id)
        keep_handle(held.session_id, handle)
    held.sandbox = handle
    return handle is not None


async def bring_compute_up(held: HeldSession, *, failure_code: str) -> str:
    """Prepare the kind's environment and create the sandbox session over the session's disks; return its id.

    The prepare's refusal raises ``prepare_refused``; the engine hosts' invalid declaration, a sign-in
    credential unread for its way hosts and the create's refusal ``create_refused``; every other failure — the
    kind's environment among them — ``failure_code``.
    """
    held.require_hold()
    sandbox = tai42_app.sandboxes.require_sandbox()
    try:
        environment = held.kind.environment(held.template)
    except Exception as exc:
        raise StepFailedError(failure_code, error_text(exc)) from exc
    try:
        prepared = await sandbox.prepare_environment(environment)
    except SandboxRefusedError as exc:
        raise StepFailedError("prepare_refused", error_text(exc)) from exc
    except Exception as exc:
        raise StepFailedError(failure_code, error_text(exc)) from exc
    try:
        engine_hosts = read_engine_hosts(held.kind)
        way_hosts = await session_way_hosts(held.kind, held.record.owner)
    except (KindDeclarationError, WayHostsUnreadError) as exc:
        raise StepFailedError("create_refused", error_text(exc)) from exc
    except Exception as exc:
        raise StepFailedError(failure_code, error_text(exc)) from exc
    spec = SandboxSessionSpec(
        prepared_environment=prepared,
        workspace_key=held.session_id,
        durability="persistent",
        network=held.record.network,
        engine_hosts=engine_hosts,
        way_hosts=way_hosts,
        home_path=environment.home_path,
        cpu=held.record.cpu,
        memory_mb=held.record.memory_mb,
        disk_class=held.record.disk_class,
        ttl_seconds=None,
    )
    try:
        handle = await sandbox.create_session(spec)
    except SandboxRefusedError as exc:
        raise StepFailedError("create_refused", error_text(exc)) from exc
    except Exception as exc:
        raise StepFailedError(failure_code, error_text(exc)) from exc
    keep_handle(held.session_id, handle)
    held.sandbox = handle
    return handle.id


async def wake_compute(held: HeldSession, *, failure_code: str) -> bool:
    """Bring the compute up where it is not, its id and ``session.woke`` written; ``False`` where it was up.

    A compute brought up runs no engine: the engine is down from here, whatever it was on the compute before.
    """
    if await running_handle(held):
        return False
    sandbox_session_id = await bring_compute_up(held, failure_code=failure_code)
    held.engine_up = False
    async with held.fenced() as write:
        await write.set(held.session_id, sandbox_session_id=sandbox_session_id)
        await write.append(held.session_id, 0, "session.woke", {})
    await held.reread()
    return True


def drop_exec_handle(held: HeldSession) -> None:
    """Drop the holder's exec handle and the worker's cached one."""
    drop_handle(held.session_id)
    held.sandbox = None


async def sleep_compute(held: HeldSession) -> None:
    """Sleep the compute, its disks kept."""
    held.require_hold()
    sandbox_session_id = held.record.sandbox_session_id
    drop_exec_handle(held)
    held.engine_up = False
    if sandbox_session_id is not None:
        await tai42_app.sandboxes.require_sandbox().sleep_session(sandbox_session_id)


async def end_compute(held: HeldSession, *, remove_disks: bool) -> None:
    """End the compute; with ``remove_disks`` both disks go, and with no ledger row the kept disks alone."""
    held.require_hold()
    sandbox = tai42_app.sandboxes.require_sandbox()
    sandbox_session_id = held.record.sandbox_session_id
    drop_exec_handle(held)
    held.engine_up = False
    if sandbox_session_id is not None and await ledger_info(sandbox_session_id) is not None:
        await sandbox.destroy_session(sandbox_session_id, remove_workspace=remove_disks)
    elif remove_disks:
        await sandbox.remove_workspace(held.session_id)


__all__ = [
    "ComputeState",
    "StepFailedError",
    "bring_compute_up",
    "compute_state",
    "drop_exec_handle",
    "end_compute",
    "ledger_info",
    "running_handle",
    "sleep_compute",
    "wake_compute",
]
