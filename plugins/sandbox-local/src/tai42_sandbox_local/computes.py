"""The compute directories of the host: how one is made, held, read and ended, and the host's lock.

A compute is a session's, under ``<root>/.tai-sandbox``, or a preparation's, under
``<root>/.tai-prepare``: one directory ``<key>.<8 hex>`` holding the kit's host-process compute
record, its suffix minted per compute so no two computes of a key share a file. The record is
written twice: without a holder as the directory is made, and with the namespace holder's identity
once that holder is ready.

The host's lock, an exclusive ``flock(2)`` on ``<root>/.tai-sandbox/lock``, is one over every worker
of the host and over both kinds of compute. A creator holds it from the directory's ``mkdir`` to its
first record, so a directory with no record read under the lock is one whose creator stopped.
"""

from __future__ import annotations

import asyncio
import ctypes
import fcntl
import functools
import logging
import os
import shutil
import signal
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from pydantic import ValidationError
from tai42_contract.sandbox import SandboxError
from tai42_kit.sandbox import (
    ClaimRenewal,
    ComputeHolder,
    ComputeMarkers,
    ComputeState,
    EnvironmentMarkers,
    ProviderRef,
    StandingCompute,
    compute_key_of,
    destroy_recorded_compute,
    list_compute_directories,
    list_compute_directories_of_key,
    mint_compute_directory,
    read_standing_computes,
    write_compute_record,
)
from tai42_kit.sandbox.host_compute_record import LOCK_WAIT_SECONDS, RECORD_NAME, current_boot_id
from tai42_kit.utils.attempt_each import attempt_each

logger = logging.getLogger(__name__)

SESSIONS_DIRECTORY = ".tai-sandbox"
_PREPARATIONS_SUBDIR = ".tai-prepare"
_LOCK_NAME = "lock"
_HOLDER_REF_KEYS = frozenset({"holder_pid", "holder_start", "boot_id"})

# How long a killed holder, and with it every process of its pid namespace, may take to be gone.
HOLDER_END_SECONDS: Final[float] = 10.0

# A Python built against an older libc, as the standalone builds are, has neither ``os.pidfd_open``
# nor ``signal.pidfd_send_signal``: both are made as system calls, whose numbers every architecture
# Python supports on Linux shares.
_SYS_PIDFD_SEND_SIGNAL = 424
_SYS_PIDFD_OPEN = 434
_syscall = ctypes.CDLL(None, use_errno=True).syscall
_syscall.restype = ctypes.c_long


@dataclass(frozen=True)
class RecordedHolder:
    """A compute's holder as its ref names it: the process's pid and start time, and the boot they are of."""

    process: ComputeHolder
    boot_id: str

    @classmethod
    def of_ref(cls, provider_ref: ProviderRef) -> RecordedHolder | None:
        """The holder ``provider_ref`` names, ``None`` for a compute not yet held; a part of an identity raises."""
        if not _HOLDER_REF_KEYS & provider_ref.keys():
            return None
        boot_id = provider_ref.get("boot_id")
        try:
            process = ComputeHolder.model_validate(
                {"pid": provider_ref.get("holder_pid"), "start_time": provider_ref.get("holder_start")}
            )
        except ValidationError as exc:
            raise SandboxError(f"the provider ref {provider_ref!r} names no whole holder: {exc}") from exc
        if not isinstance(boot_id, str):
            raise SandboxError(f"the provider ref {provider_ref!r} names no whole holder: it names no boot")
        return cls(process=process, boot_id=boot_id)

    def stands(self) -> bool:
        """Whether this very process still runs: the host's boot, and the start time of the pid, read now.

        A descriptor of the process opened before a true answer is this process's, never that of one
        that took its pid.
        """
        return self.boot_id == current_boot_id() and self.process.stands()


def holder_gone(owner: str) -> SandboxError:
    """The failure of an act on a holder that no longer stands, ``owner`` naming whose namespaces it held."""
    return SandboxError(f"the namespace holder of {owner} is gone")


class HostComputes:
    """The compute directories under one root of the host, which every worker on it shares."""

    def __init__(self, root: Path) -> None:
        """Bind ``root``, resolved: a compute directory has one name whatever spelling of the root a worker reads."""
        root = root.resolve()
        self._sessions = root / SESSIONS_DIRECTORY
        self._preparations = root / _PREPARATIONS_SUBDIR

    @asynccontextmanager
    async def lock(self) -> AsyncIterator[None]:
        """Hold the host's lock; the kernel releases it when the process that holds it ends.

        A hold is not re-entrant: :meth:`make`, :meth:`sessions`, :meth:`preparations`,
        :meth:`end_leftovers` and :meth:`end_on` take it themselves, so none is called inside one. A
        lock held elsewhere is tried again every :data:`LOCK_WAIT_SECONDS`.
        """
        path = self._sessions / _LOCK_NAME
        try:
            os.makedirs(self._sessions, exist_ok=True)
            lock_fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC)
        except OSError as exc:
            raise SandboxError(f"the host's lock {path} cannot be opened: {exc}") from exc
        try:
            while True:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    await asyncio.sleep(LOCK_WAIT_SECONDS)
                    continue
                except OSError as exc:
                    raise SandboxError(f"the host's lock {path} cannot be taken: {exc}") from exc
                break
            yield
        finally:
            os.close(lock_fd)

    async def make(self, markers: ComputeMarkers | EnvironmentMarkers) -> Path:
        """Make a fresh compute directory for ``markers`` with its record, not yet held, and return it.

        One whose record is not written is removed before this raises.
        """
        async with self.lock():
            directory = mint_compute_directory(self._parent_of(markers), markers.key)
            try:
                await write_compute_record(directory, markers=markers, holder=None)
            except BaseException as failed:
                try:
                    shutil.rmtree(directory)
                except OSError as exc:
                    failed.add_note(f"the compute directory {directory} could not be removed: {exc}")
                raise
        return directory

    async def sessions(self) -> list[StandingCompute]:
        """Every session's compute that stands, not yet held or held, and each dead one whose removal failed."""
        return await self._read(list_compute_directories(self._sessions))

    async def preparations(self) -> list[StandingCompute]:
        """Every preparation's compute that stands, not yet held or held, and each dead one whose removal failed."""
        return await self._read(list_compute_directories(self._preparations))

    async def end_leftovers(self, markers: ComputeMarkers | EnvironmentMarkers, renew: ClaimRenewal) -> None:
        """End every compute standing on the key of ``markers``, whose claim the caller holds.

        ``renew`` renews that claim first, where any compute stands on the key, and ends nothing where it raises.
        """
        if not self.stand_on(markers):
            return
        await renew()
        for directory in await self.end_on(markers):
            logger.warning("ended the compute %s left on %s", directory, markers.owner)

    def stand_on(self, markers: ComputeMarkers | EnvironmentMarkers) -> bool:
        """Whether any compute directory stands on the key of ``markers``."""
        return bool(self._directories_on_key(markers))

    async def end_on(self, markers: ComputeMarkers | EnvironmentMarkers) -> list[Path]:
        """End every compute standing on the key of ``markers``, each whatever the others' outcome.

        Returns the directories this call removed; the first failed end raises, the rest noted on it.
        """
        removed: list[Path] = []

        async def end(compute: StandingCompute) -> None:
            if await end_compute(compute.provider_ref):
                removed.append(compute.directory)

        await attempt_each(
            functools.partial(end, compute) for compute in await self._read(self._directories_on_key(markers))
        )
        return removed

    def _directories_on_key(self, markers: ComputeMarkers | EnvironmentMarkers) -> list[Path]:
        return list_compute_directories_of_key(self._parent_of(markers), markers.key)

    def _parent_of(self, markers: ComputeMarkers | EnvironmentMarkers) -> Path:
        return self._preparations if isinstance(markers, EnvironmentMarkers) else self._sessions

    async def _read(self, directories: Iterable[Path]) -> list[StandingCompute]:
        """The one reading of compute directories: those that stand; a dead one and one with no record are removed.

        A dead one whose removal fails is returned with the failure.
        """
        directories = list(directories)
        for directory in directories:
            if not _has_record(directory):
                await self._remove_if_unrecorded(directory)
        return await read_standing_computes(directories, end_holder=_end_recorded_holder)

    async def _remove_if_unrecorded(self, directory: Path) -> None:
        """Remove ``directory`` where, its creator's hold of the lock over, it still has no record."""
        async with self.lock():
            if _has_record(directory):
                return
            try:
                shutil.rmtree(directory)
            except FileNotFoundError:
                return
            except OSError as exc:
                raise SandboxError(f"the compute directory {directory} cannot be removed: {exc}") from exc
        logger.warning(
            "removed the compute directory %s of the key %s: it has no record", directory, compute_key_of(directory)
        )


async def record_holder(
    directory: Path, markers: ComputeMarkers | EnvironmentMarkers, holder: ComputeHolder
) -> ProviderRef:
    """Write ``holder`` into the record of the compute ``directory`` made for ``markers``, and return the held ref.

    ``holder`` is the namespace's init as the host sees it, not the process that spawned it. A
    directory removed meanwhile raises, and the caller ends the holder.
    """
    record = await write_compute_record(directory, markers=markers, holder=holder)
    return StandingCompute(directory=directory, record=record, state=ComputeState.HELD).provider_ref


async def end_compute(provider_ref: ProviderRef) -> bool:
    """End the compute ``provider_ref`` names: its holder killed, its directory removed; whether this call removed it.

    A holder recorded since a ref that names none is killed too, before the directory goes. A
    compute that is gone is a no-op.
    """
    await _end_holder(provider_ref)
    return await destroy_recorded_compute(provider_ref, end_holder=_end_recorded_holder)


async def _end_recorded_holder(compute: StandingCompute) -> None:
    await _end_holder(compute.provider_ref)


async def _end_holder(provider_ref: ProviderRef) -> None:
    """Kill the holder ``provider_ref`` names and return once it is gone; one already gone is signalled nothing."""
    holder = RecordedHolder.of_ref(provider_ref)
    if holder is None:
        return
    pid = holder.process.pid
    try:
        holder_fd = _open_process(pid)
    except ProcessLookupError:
        return
    except OSError as exc:
        raise SandboxError(f"the namespace holder, process {pid}, cannot be opened: {exc}") from exc
    try:
        if not holder.stands():
            return
        try:
            _kill_process(holder_fd)
        except ProcessLookupError:
            return
        except OSError as exc:
            raise SandboxError(f"the namespace holder, process {pid}, cannot be killed: {exc}") from exc
        await _wait_ended(holder_fd, pid)
    finally:
        os.close(holder_fd)


def _open_process(pid: int) -> int:
    """A close-on-exec descriptor of process ``pid`` (``pidfd_open(2)``), its own whoever takes the pid later."""
    return _system_call(_SYS_PIDFD_OPEN, pid, 0)


def _kill_process(process_fd: int) -> None:
    """``SIGKILL`` the process of ``process_fd`` (``pidfd_send_signal(2)``) and never another under its pid."""
    _system_call(_SYS_PIDFD_SEND_SIGNAL, process_fd, signal.SIGKILL, 0, 0)


def _system_call(number: int, *arguments: int) -> int:
    """Make system call ``number``; a failure raises the :class:`OSError` of its errno."""
    result = _syscall(*(ctypes.c_long(value) for value in (number, *arguments)))
    if result == -1:
        errno = ctypes.get_errno()
        raise OSError(errno, os.strerror(errno))
    return result


async def _wait_ended(process_fd: int, pid: int) -> None:
    """Wait until the process of ``process_fd`` ended: a pid namespace's init ends after every process in it."""
    loop = asyncio.get_running_loop()
    ended = asyncio.Event()
    loop.add_reader(process_fd, ended.set)
    try:
        async with asyncio.timeout(HOLDER_END_SECONDS):
            await ended.wait()
    except TimeoutError as exc:
        raise SandboxError(
            f"the namespace holder, process {pid}, did not end within {HOLDER_END_SECONDS}s of its kill"
        ) from exc
    finally:
        loop.remove_reader(process_fd)


def _has_record(directory: Path) -> bool:
    """Whether a record stands in ``directory``; ``False`` too where the directory is gone."""
    try:
        os.stat(directory / RECORD_NAME)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise SandboxError(f"the compute directory {directory} cannot be read: {exc}") from exc
    return True
