"""The host-process compute record: how a provider whose compute is a process of the host lists it.

One record per compute, :data:`RECORD_NAME` in a compute directory under a parent the provider
names. A compute directory is named by its resolved path, one name for every worker whatever
spelling of the parent each reads. The directory is the compute's whole footprint, made with its
record by :func:`make_compute_directory` and removed whole, its record last. A record names the
session's workspace key, its row's id and its durability, the host's boot id, the holder's identity
(its pid and its start time) once the holder is up, and the provider's own fields beside them. A
write lands whole or not at all: the record is written to a file beside it, flushed, then renamed
over it; the directory is not flushed.

A record reads in one of three states: not yet held (of this boot, naming no holder), held (of
this boot, its holder standing with that identity) and dead (of another boot, or its holder gone or
carrying another start time). The reading of a compute directory removes a dead one's directory,
logged at warning, and lists nothing for it; a directory with no record is passed over.

The removal and the write each hold an exclusive ``flock(2)`` on the compute directory for their
whole act. The removal reads the record again under it and has the provider end a holder it finds
standing before the directory goes; a write that finds its directory gone fails. A record or a
directory gone (``ENOENT``) at a read or a removal is another worker's removal: nothing is listed
and the removal is done. Bytes that are no record, and a removal failing for any other cause, raise;
a removal that fails leaves the record standing, so the next reading meets it again, unless its
write-back fails too: that is noted on the raised error, and the directory is left with no record.
"""

from __future__ import annotations

import asyncio
import enum
import fcntl
import logging
import os
import shutil
import tempfile
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from pydantic import BaseModel, ConfigDict, JsonValue, ValidationError
from tai42_contract.sandbox import SandboxDurability, SandboxError, SandboxSessionSpec

from tai42_kit.sandbox.base import LABEL_SESSION, LabelledObject

logger = logging.getLogger(__name__)

RECORD_NAME = "compute.json"
# The pause between two tries of a held lock, whoever holds it: another process or another coroutine of this one.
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
    """A compute directory's record as written: the session's compute, the boot, the holder, the provider's fields."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    workspace_key: str
    session_id: str
    durability: SandboxDurability
    boot_id: str
    holder: ComputeHolder | None
    fields: dict[str, JsonValue]


class ComputeState(enum.Enum):
    """The state a record of a compute that still stands reads in."""

    NOT_YET_HELD = "not yet held"
    HELD = "held"


@dataclass(frozen=True)
class StandingCompute:
    """A compute that still stands: its directory, its record whole and the state it read in."""

    directory: Path
    record: ComputeRecord
    state: ComputeState

    @property
    def labelled_object(self) -> LabelledObject:
        """The compute as the provider's listing names it, its descriptor the compute directory's resolved path."""
        return LabelledObject(
            workspace_key=self.record.workspace_key,
            durability=self.record.durability,
            descriptor=str(self.directory),
        )


EndHolder = Callable[[StandingCompute], Awaitable[None]]
"""The provider's end of a held compute's holder, which a removal runs before the directory goes."""


@dataclass(frozen=True)
class MadeCompute:
    """A compute directory a create made with its record, and an ephemeral session's workspace inside it."""

    directory: Path
    scratch: Path | None


def current_boot_id() -> str:
    """The host's boot id: one value per boot."""
    try:
        return _BOOT_ID_PATH.read_text(encoding="ascii").strip()
    except OSError as exc:
        raise SandboxError(f"the host's boot id cannot be read from {_BOOT_ID_PATH}: {exc}") from exc


async def write_compute_record(
    directory: Path,
    *,
    workspace_key: str,
    session_id: str,
    durability: SandboxDurability,
    holder: ComputeHolder | None,
    fields: Mapping[str, JsonValue] | None = None,
) -> None:
    """Write ``directory``'s record, whole and flushed, under the directory's lock; a directory gone fails it."""
    payload = ComputeRecord(
        workspace_key=workspace_key,
        session_id=session_id,
        durability=durability,
        boot_id=current_boot_id(),
        holder=holder,
        fields=dict(fields or {}),
    ).model_dump_json()
    async with _directory_lock(directory) as directory_fd:
        if directory_fd is None:
            raise SandboxError(f"the compute directory {directory} is gone: its record cannot be written")
        _write_record(directory, directory_fd, payload)


async def make_compute_directory(parent: Path, spec: SandboxSessionSpec, *, end_holder: EndHolder) -> MadeCompute:
    """Make a fresh compute directory ``<parent>/<key>.<suffix>`` for ``spec`` with its record, this process its holder.

    The parent is resolved first. An ephemeral spec's workspace is a fresh directory inside it. A
    record that cannot be written removes the directory, which no reader knows yet; a workspace that
    cannot be made removes the directory through :func:`remove_compute_directory`.
    """
    key = spec.workspace_key
    session_id = spec.labels.get(LABEL_SESSION)
    if key is None or session_id is None:
        raise SandboxError(
            f"a policy-resolved sandbox spec reached the provider with no workspace_key or no {LABEL_SESSION!r} label"
        )
    parent = parent.resolve()
    directory = parent / f"{key}.{uuid.uuid4().hex}"
    try:
        os.makedirs(parent, exist_ok=True)
        os.mkdir(directory)
    except OSError as exc:
        raise SandboxError(f"the compute directory {directory} cannot be made: {exc}") from exc
    try:
        await write_compute_record(
            directory,
            workspace_key=key,
            session_id=session_id,
            durability=spec.durability,
            holder=ComputeHolder.of_process(os.getpid()),
        )
    except SandboxError as failed:
        try:
            shutil.rmtree(directory)
        except OSError as exc:
            failed.add_note(f"the compute directory {directory} could not be removed: {exc}")
        raise
    if spec.durability == "persistent":
        return MadeCompute(directory=directory, scratch=None)
    try:
        scratch = Path(tempfile.mkdtemp(dir=directory))
    except OSError as exc:
        await remove_compute_directory(directory, end_holder=end_holder)
        raise SandboxError(f"the workspace in the compute directory {directory} cannot be made: {exc}") from exc
    return MadeCompute(directory=directory, scratch=scratch)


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


async def read_standing_computes(directories: Iterable[Path], *, end_holder: EndHolder) -> list[StandingCompute]:
    """The computes of ``directories`` that still stand, each record whole; a dead one's directory removed.

    A directory with no record, or gone before its read, lists nothing.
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
        if await remove_compute_directory(directory, end_holder=end_holder):
            logger.warning(
                "removed the compute of workspace %s at %s, a compute that no longer stands: %s",
                record.workspace_key,
                directory,
                death,
            )
    return standing


async def remove_compute_directory(directory: Path, *, end_holder: EndHolder) -> bool:
    """Remove ``directory`` whole, acting on its record as it stands under the directory's lock.

    A holder that stands is ended through ``end_holder`` before the directory goes. Returns whether
    this call removed it: ``False`` where the directory or its record is gone, or it holds no record.
    """
    async with _directory_lock(directory) as directory_fd:
        if directory_fd is None:
            return False
        record = _read_record(directory, directory_fd=directory_fd)
        if record is None:
            return False
        if record.holder is not None and _death_of(record) is None:
            await end_holder(StandingCompute(directory=directory, record=record, state=ComputeState.HELD))
        return _remove_record_last(directory, directory_fd, record)


async def list_compute_objects(parent: Path, *, end_holder: EndHolder) -> list[LabelledObject]:
    """The listing of a host-process provider: every compute standing under ``parent``, as its labelled object.

    A dead one's directory is removed and not listed, a directory with no record is passed over, and
    a ``parent`` not there lists nothing.
    """
    standing = await read_standing_computes(list_compute_directories(parent), end_holder=end_holder)
    return [compute.labelled_object for compute in standing]


async def destroy_compute_object(obj: LabelledObject, *, end_holder: EndHolder) -> None:
    """Destroy a listed compute: its directory removed whole, a standing holder ended first; a gone one is a no-op."""
    await remove_compute_directory(Path(obj.descriptor), end_holder=end_holder)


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
                shutil.rmtree(name, dir_fd=directory_fd)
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
async def _directory_lock(directory: Path) -> AsyncIterator[int | None]:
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
        raise SandboxError(f"the compute directory {directory} cannot be opened: {exc}") from exc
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
                raise SandboxError(f"the lock on the compute directory {directory} cannot be taken: {exc}") from exc
            break
        yield directory_fd
    finally:
        # Closing the descriptor releases the lock.
        os.close(directory_fd)
