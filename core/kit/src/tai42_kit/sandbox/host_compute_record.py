"""The host-process compute record: how a provider whose compute is a process of the host lists it.

A compute is a session's, or the one a preparation of an environment runs in; its record carries the
kit's markers saying which. One record per compute, :data:`RECORD_NAME`, in a compute directory
named by its resolved path, one name for every worker whatever spelling of the parent each reads. A
record reads in one of three states: not yet held (of this boot, naming no holder), held (of this
boot, its holder standing with that identity) and dead (of another boot, or its holder gone or
carrying another start time). A compute directory is made with its record not yet held; its creator
writes it again with the holder it started. The removal and the write each hold an exclusive
``flock(2)`` on the compute directory for their whole act (:func:`hold_directory_lock`), so neither
runs inside the other; a record or a directory gone (``ENOENT``) at a read or a removal is another
worker's removal.
"""

from __future__ import annotations

import asyncio
import enum
import fcntl
import logging
import os
import secrets
import shutil
import tempfile
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Final

from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError
from tai42_contract.sandbox import SandboxError

from tai42_kit.sandbox.claims import ClaimRenewal
from tai42_kit.sandbox.fallen_compute import remove_fallen_compute
from tai42_kit.sandbox.host_tree_removal import remove_host_tree
from tai42_kit.sandbox.markers import ComputeMarkers, EnvironmentMarkers
from tai42_kit.sandbox.provider_seam import ListedCompute, ListedEnvironment, ProviderObject, ProviderRef

logger = logging.getLogger(__name__)

RECORD_NAME = "compute.json"
LOCK_WAIT_SECONDS: Final[float] = 0.05
_STAGED_NAME = "compute.json.staged"
_BOOT_ID_PATH = Path("/proc/sys/kernel/random/boot_id")

# A zombie or dead task has ended; its ``stat`` stays readable until its parent reaps it.
_ENDED_TASK_STATES = frozenset({"Z", "X"})


class ComputeHolder(BaseModel):
    """The identity of the process that holds a compute: its pid and its start time in clock ticks since boot."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    pid: int
    start_time: int

    @classmethod
    def of_process(cls, pid: int) -> ComputeHolder:
        """The identity of the standing process ``pid``; raises :class:`SandboxError` where none stands."""
        identity = _identity_of(pid)
        if identity is None:
            raise SandboxError(f"process {pid} does not stand: it cannot hold a compute")
        return identity

    def stands(self) -> bool:
        """Whether the process with this identity still runs."""
        return _identity_of(self.pid) == self


class ComputeRecord(BaseModel):
    """A compute directory's record as written: whose compute it is, the boot, the holder, the provider's fields."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    markers: Annotated[ComputeMarkers | EnvironmentMarkers, Field(discriminator="kind")]
    boot_id: str
    holder: ComputeHolder | None
    fields: dict[str, JsonValue]


class ComputeState(enum.Enum):
    """The state a compute's record reads in."""

    NOT_YET_HELD = "not yet held"
    HELD = "held"
    DEAD = "dead"


@dataclass(frozen=True)
class StandingCompute:
    """A compute whose directory still stands: the directory, its record whole and the state it read in.

    A dead one stands only as its removal failed, with ``removal_failure``.
    """

    directory: Path
    record: ComputeRecord
    state: ComputeState
    removal_failure: SandboxError | None = None

    @property
    def provider_ref(self) -> ProviderRef:
        """The compute's ref, as its record reads."""
        return _ref_of(self.directory, self.record)

    @property
    def listed_object(self) -> ProviderObject:
        """The compute as the provider's listing names it."""
        markers = self.record.markers
        if isinstance(markers, EnvironmentMarkers):
            return ListedEnvironment(cache_key=markers.cache_key, removal_failure=self.removal_failure)
        return ListedCompute(
            workspace_key=markers.workspace_key,
            durability=markers.durability,
            row_id=markers.row_id,
            provider_ref=self.provider_ref,
            removal_failure=self.removal_failure,
        )


EndHolder = Callable[[StandingCompute], Awaitable[None]]
"""The provider's end of a held compute's holder, which a removal runs before the directory goes."""


@dataclass(frozen=True)
class MadeCompute:
    """A compute directory made with its record, and an ephemeral session's workspace inside it."""

    directory: Path
    record: ComputeRecord
    scratch: Path | None

    @property
    def provider_ref(self) -> ProviderRef:
        """The compute's ref, as its record was written."""
        return _ref_of(self.directory, self.record)


def _ref_of(directory: Path, record: ComputeRecord) -> ProviderRef:
    """A compute's ref: its directory, and, once held, its holder's identity and the boot that identity is of."""
    ref: ProviderRef = {"dir": str(directory)}
    if record.holder is not None:
        ref |= {"holder_pid": record.holder.pid, "holder_start": record.holder.start_time, "boot_id": record.boot_id}
    return ref


def compute_directory_of(provider_ref: ProviderRef) -> Path:
    """The compute directory ``provider_ref`` names; raises :class:`SandboxError` where it names none."""
    directory = provider_ref.get("dir")
    if not isinstance(directory, str) or not os.path.isabs(directory):
        raise SandboxError(f"the provider ref {provider_ref!r} names no compute directory")
    return Path(directory)


def current_boot_id() -> str:
    """The host's boot id: one value per boot."""
    try:
        return _BOOT_ID_PATH.read_text(encoding="ascii").strip()
    except OSError as exc:
        raise SandboxError(f"the host's boot id cannot be read from {_BOOT_ID_PATH}: {exc}") from exc


async def write_compute_record(
    directory: Path,
    *,
    markers: ComputeMarkers | EnvironmentMarkers,
    holder: ComputeHolder | None,
    fields: Mapping[str, JsonValue] | None = None,
) -> ComputeRecord:
    """Write ``directory``'s record, whole and flushed, under the directory's lock; a directory gone fails it."""
    record = ComputeRecord(markers=markers, boot_id=current_boot_id(), holder=holder, fields=dict(fields or {}))
    async with hold_directory_lock(directory) as directory_fd:
        if directory_fd is None:
            raise SandboxError(f"the compute directory {directory} is gone: its record cannot be written")
        _write_record(directory, directory_fd, record.model_dump_json())
    return record


async def make_compute_directory(
    parent: Path,
    markers: ComputeMarkers | EnvironmentMarkers,
    *,
    end_holder: EndHolder,
    fields: Mapping[str, JsonValue] | None = None,
) -> MadeCompute:
    """Make a fresh compute directory with its record, not yet held.

    The directory is minted under the resolved ``parent`` for the key ``markers`` name; ``fields`` are
    the provider's fields of the record. An ephemeral session's workspace is a fresh directory inside it. A
    record that cannot be written removes the directory, which no reader knows yet; a workspace that
    cannot be made removes the directory through :func:`remove_compute_directory`. The caller records
    the holder it starts with :func:`write_compute_record`.
    """
    directory = mint_compute_directory(parent.resolve(), markers.key)
    try:
        record = await write_compute_record(directory, markers=markers, holder=None, fields=fields)
    except SandboxError as failed:
        try:
            shutil.rmtree(directory)
        except OSError as exc:
            failed.add_note(f"the compute directory {directory} could not be removed: {exc}")
        raise
    if isinstance(markers, EnvironmentMarkers) or markers.durability == "persistent":
        return MadeCompute(directory=directory, record=record, scratch=None)
    try:
        scratch = Path(tempfile.mkdtemp(dir=directory))
    except OSError as exc:
        await remove_compute_directory(directory, end_holder=end_holder)
        raise SandboxError(f"the workspace in the compute directory {directory} cannot be made: {exc}") from exc
    return MadeCompute(directory=directory, record=record, scratch=scratch)


def mint_compute_directory(parent: Path, key: str) -> Path:
    """Make ``<parent>/<key>.<8 hex>`` under a name no directory has, ``parent`` made where missing."""
    try:
        os.makedirs(parent, exist_ok=True)
        while True:
            directory = parent / f"{key}.{secrets.token_hex(4)}"
            try:
                os.mkdir(directory)
            except FileExistsError:
                continue
            return directory
    except OSError as exc:
        raise SandboxError(f"a compute directory of the key {key} cannot be made in {parent}: {exc}") from exc


def compute_key_of(directory: Path) -> str:
    """The key the name of a compute directory :func:`mint_compute_directory` made carries."""
    return directory.name.rpartition(".")[0]


def list_compute_directories(parent: Path) -> list[Path]:
    """Every directory of the resolved ``parent``, sorted; none where ``parent`` is not there."""
    parent = parent.resolve()
    try:
        with os.scandir(parent) as entries:
            return sorted(Path(entry.path) for entry in entries if entry.is_dir(follow_symlinks=False))
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise SandboxError(f"the compute directories in {parent} cannot be read: {exc}") from exc


def list_compute_directories_of_key(parent: Path, key: str) -> list[Path]:
    """The compute directories of the resolved ``parent`` minted for ``key``, sorted."""
    return [directory for directory in list_compute_directories(parent) if compute_key_of(directory) == key]


async def remove_computes_left_on_key(parent: Path, key: str, *, renew: ClaimRenewal, end_holder: EndHolder) -> None:
    """Remove every compute standing under ``parent`` on ``key``: what a creator that stopped left behind.

    Where any stands, ``renew`` is awaited before the first removal, so a creator whose claim lapsed
    removes nothing; where none stands it is not called.
    """
    leftovers = list_compute_directories_of_key(parent, key)
    if leftovers:
        await renew()
    for directory in leftovers:
        if await remove_compute_directory(directory, end_holder=end_holder):
            logger.warning("removed the compute %s left on key %s", directory, key)


async def read_standing_computes(directories: Iterable[Path], *, end_holder: EndHolder) -> list[StandingCompute]:
    """The computes of ``directories`` that still stand, each record whole; a dead one's directory removed.

    A dead one whose removal fails is returned with that failure, the others read all the same. A
    directory with no record, or gone before its read, lists nothing.
    """
    standing: list[StandingCompute] = []
    for directory in directories:
        record = _read_record(directory, directory_fd=None)
        if record is None:
            continue
        death = _death_of(record)
        if death is None:
            standing.append(StandingCompute(directory=directory, record=record, state=_state_of(record)))
            continue
        failure = await remove_fallen_compute(
            lambda directory=directory: remove_compute_directory(directory, end_holder=end_holder),
            owner=record.markers.owner,
            descriptor=str(directory),
            why=death,
        )
        if failure is not None:
            standing.append(
                StandingCompute(directory=directory, record=record, state=ComputeState.DEAD, removal_failure=failure)
            )
    return standing


async def remove_compute_directory(directory: Path, *, end_holder: EndHolder) -> bool:
    """Remove ``directory`` whole, acting on its record as it stands under the directory's lock.

    A holder that stands is ended through ``end_holder`` before the directory goes. Returns whether
    this call removed it: ``False`` where the directory or its record is gone, or it holds no record.
    """
    async with hold_directory_lock(directory) as directory_fd:
        if directory_fd is None:
            return False
        record = _read_record(directory, directory_fd=directory_fd)
        if record is None:
            return False
        if record.holder is not None and _death_of(record) is None:
            await end_holder(StandingCompute(directory=directory, record=record, state=ComputeState.HELD))
        return _remove_record_last(directory, directory_fd, record)


async def list_compute_objects(parent: Path, *, end_holder: EndHolder) -> list[ProviderObject]:
    """The listing of a host-process provider: every compute standing under ``parent``, as its listed object.

    A dead one's directory is removed and not listed, or listed with the failure of its removal; a
    directory with no record is passed over, and a ``parent`` not there lists nothing.
    """
    standing = await read_standing_computes(list_compute_directories(parent), end_holder=end_holder)
    return [compute.listed_object for compute in standing]


async def destroy_recorded_compute(provider_ref: ProviderRef, *, end_holder: EndHolder) -> bool:
    """Destroy the compute of ``provider_ref``: its directory removed whole, a standing holder ended first.

    A gone one is a no-op. Returns whether this call removed it (:func:`remove_compute_directory`).
    """
    return await remove_compute_directory(compute_directory_of(provider_ref), end_holder=end_holder)


def _remove_record_last(directory: Path, directory_fd: int, record: ComputeRecord) -> bool:
    """Remove ``directory`` whole, its record last; ``False`` where the directory is gone.

    A removal that fails leaves the record standing, so the next reading meets it again: one that
    fails once the record is gone writes it back before it raises. A write-back that fails too is
    noted on the raised error and leaves the directory with no record.
    """
    try:
        _remove_entries_but_the_record(directory_fd)
        os.unlink(RECORD_NAME, dir_fd=directory_fd)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise SandboxError(f"the compute directory {directory} cannot be removed: {exc}") from exc
    try:
        os.rmdir(directory)
    except FileNotFoundError:
        return False
    except OSError as exc:
        failed = SandboxError(f"the compute directory {directory} cannot be removed: {exc}")
        try:
            _write_record(directory, directory_fd, record.model_dump_json())
        except SandboxError as unwritten:
            failed.add_note(f"its record could not be written back: {unwritten}")
        raise failed from exc
    return True


def _remove_entries_but_the_record(directory_fd: int) -> None:
    """Remove every entry of the directory ``directory_fd`` but its record; an entry gone meanwhile is skipped."""
    with os.scandir(directory_fd) as entries:
        found = [(entry.name, entry.is_dir(follow_symlinks=False)) for entry in entries if entry.name != RECORD_NAME]
    for name, is_directory in found:
        try:
            if is_directory:
                remove_host_tree(name, dir_fd=directory_fd)
            else:
                os.unlink(name, dir_fd=directory_fd)
        except FileNotFoundError:
            continue


def _write_record(directory: Path, directory_fd: int, payload: str) -> None:
    """Write ``payload`` as the record of the directory ``directory_fd``, whole and flushed, by a rename."""
    try:
        staged = os.open(_STAGED_NAME, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_CLOEXEC, 0o600, dir_fd=directory_fd)
        with os.fdopen(staged, "wb") as handle:
            handle.write(payload.encode())
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(_STAGED_NAME, RECORD_NAME, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
    except FileNotFoundError as exc:
        raise SandboxError(f"the compute directory {directory} is gone: its record cannot be written") from exc
    except OSError as exc:
        raise SandboxError(f"the compute record in {directory} cannot be written: {exc}") from exc


def _identity_of(pid: int) -> ComputeHolder | None:
    """The identity of process ``pid`` from ``/proc/<pid>/stat``, or ``None`` where it does not run."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except (FileNotFoundError, ProcessLookupError):
        return None
    except OSError as exc:
        raise SandboxError(f"the state of process {pid} cannot be read: {exc}") from exc
    # The command name before the fields may hold any character, a ``)`` too.
    fields = stat.rpartition(")")[2].split()
    if fields[0] in _ENDED_TASK_STATES:
        return None
    return ComputeHolder(pid=pid, start_time=int(fields[19]))


def _death_of(record: ComputeRecord) -> str | None:
    """Why ``record``'s compute no longer stands, or ``None`` where it stands."""
    if record.boot_id != current_boot_id():
        return f"its record was written in another boot ({record.boot_id})"
    holder = record.holder
    if holder is not None and not holder.stands():
        return f"its holder, process {holder.pid} started at tick {holder.start_time}, no longer runs"
    return None


def _state_of(record: ComputeRecord) -> ComputeState:
    return ComputeState.NOT_YET_HELD if record.holder is None else ComputeState.HELD


def _read_record(directory: Path, *, directory_fd: int | None) -> ComputeRecord | None:
    """``directory``'s record, read through ``directory_fd`` where given; ``None`` where it or its directory is gone."""
    try:
        if directory_fd is None:
            data = (directory / RECORD_NAME).read_bytes()
        else:
            with os.fdopen(os.open(RECORD_NAME, os.O_RDONLY | os.O_CLOEXEC, dir_fd=directory_fd), "rb") as handle:
                data = handle.read()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise SandboxError(f"the compute record in {directory} cannot be read: {exc}") from exc
    try:
        return ComputeRecord.model_validate_json(data)
    except ValidationError as exc:
        raise SandboxError(f"{directory / RECORD_NAME} holds no compute record: {exc}") from exc


@asynccontextmanager
async def hold_directory_lock(directory: Path) -> AsyncIterator[int | None]:
    """Hold an exclusive ``flock`` on ``directory``, yielding its descriptor, or ``None`` where it is gone.

    A held lock is tried again every :data:`LOCK_WAIT_SECONDS`, whoever holds it — another process
    or another coroutine of this one, each call opening its own descriptor; a cancellation lands
    between two tries and takes nothing.
    """
    try:
        directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except FileNotFoundError:
        directory_fd = None
    except OSError as exc:
        raise SandboxError(f"the directory {directory} cannot be opened: {exc}") from exc
    if directory_fd is None:
        yield None
        return
    try:
        while True:
            try:
                fcntl.flock(directory_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                await asyncio.sleep(LOCK_WAIT_SECONDS)
                continue
            except OSError as exc:
                raise SandboxError(f"the lock on the directory {directory} cannot be taken: {exc}") from exc
            break
        yield directory_fd
    finally:
        # Closing the descriptor releases the lock.
        os.close(directory_fd)
