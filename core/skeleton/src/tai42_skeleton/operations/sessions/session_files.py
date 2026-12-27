"""The files door: files moved between the person and a session's ``/workspace``, served by the route's worker.

The act is no command: it needs the compute up, and the wake that brings it up is one. The point of
the log is taken first, then the state decides — ``opening`` waits for the open, ``expired`` serves a
get and a listing and refuses a put, ``closing`` and ``closed`` refuse — then ``last_files_at`` is
written and the compute read: ``running`` is served, any other has a ``wake`` written and the route
waits for its end on the log, the state read again once the compute is up; a kind that is not installed is refused
before the ``wake``, which nothing would execute. ``last_files_at`` is written every
third of the session's idle limit while the transfer runs and when it ends.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Awaitable, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from psycopg.errors import ForeignKeyViolation
from tai42_contract.app import tai42_app
from tai42_contract.errors import ErrorKind, OperationError, UnavailableError, error_kind
from tai42_contract.sandbox import (
    SandboxError,
    SandboxFileNotFoundError,
    SandboxIsADirectoryError,
    SandboxPathOutsideWorkspaceError,
    SandboxPlatformPathError,
    SandboxPutFileBoundError,
    SandboxRefusedError,
    SandboxSession,
)
from tai42_contract.sandbox.models import SandboxDirEntry
from tai42_contract.sessions import SessionRecord

from tai42_skeleton.operations.errors import (
    BadRequestError,
    ConflictError,
    NotFoundError,
    NotSupportedError,
    PayloadTooLargeError,
)
from tai42_skeleton.operations.sessions.session_views import not_yours, reached_session
from tai42_skeleton.sessions.actor.compute import compute_state
from tai42_skeleton.sessions.actor.workers import hold_and_serve
from tai42_skeleton.sessions.ended import ended_detail, state_read
from tai42_skeleton.sessions.event_wait import WaitSessionRemovedError, first_event_after
from tai42_skeleton.sessions.kind_registry import installed_kind
from tai42_skeleton.sessions.log import LoggedEvent
from tai42_skeleton.sessions.store import mark_files_act, newest_event_seq, read_record
from tai42_skeleton.sessions.writes import session_write

#: The ``error`` codes a ``wake`` that failed on an ``expired`` session ends with.
_WAKE_FAILURE_CODES = frozenset({"wake_failed", "prepare_refused", "create_refused"})

#: The door's answer to a refusal of the sandbox contract by the kind its class carries; the outside-the-workspace,
#: platform-path, put-bound and not-found refusals are answered with the door's own texts in ``_provider_answered``
#: before it.
_REFUSAL_ANSWERS: dict[ErrorKind, type[OperationError]] = {
    ErrorKind.BAD_INPUT: BadRequestError,
    ErrorKind.NOT_FOUND: NotFoundError,
    ErrorKind.CONFLICT: ConflictError,
    ErrorKind.UNAVAILABLE: NotSupportedError,
}


def _now() -> datetime:
    return datetime.now(UTC)


def _refuse_by_state(record: SessionRecord, *, put: bool) -> None:
    state = state_read(record, _now())
    if state in {"closing", "closed"} or (put and state == "expired"):
        raise ConflictError(ended_detail(record, _now()) or f"session {record.id} is {state}")


def _opened_or_failed(event: LoggedEvent) -> bool:
    return event.event in {"session.opened", "session.failed"}


def _wake_ended(event: LoggedEvent) -> bool:
    if event.event in {"session.woke", "session.failed"}:
        return True
    return event.event == "error" and event.data.get("code") in {*_WAKE_FAILURE_CODES, "wake_refused"}


async def _reread(session_id: str) -> SessionRecord:
    record = await read_record(session_id)
    if record is None:
        raise not_yours(session_id)
    return record


async def _waited(session_id: str, after: int, ends: Any) -> LoggedEvent:
    try:
        return await first_event_after(session_id, after, ends)
    except WaitSessionRemovedError as exc:
        raise not_yours(session_id) from exc


async def _wake(record: SessionRecord, after: int) -> None:
    """Write the ``wake`` and wait on the log for its end; its failure or refusal answers the door's ``409``."""
    session_id = record.id
    if installed_kind(record.kind) is None:
        raise ConflictError(f"session {session_id} is asleep and cannot wake: kind {record.kind} is not installed")
    try:
        async with session_write() as write:
            await write.write_command(session_id, "wake", {})
    except ForeignKeyViolation as exc:
        raise not_yours(session_id) from exc
    await hold_and_serve(session_id)
    ended = await _waited(session_id, after, _wake_ended)
    if ended.event == "session.woke":
        return
    if ended.event == "error" and ended.data.get("code") == "wake_refused":
        raise ConflictError(str(ended.data.get("message")))
    raise ConflictError(f"session {session_id} failed to wake: {ended.data.get('message')}")


async def _served_handle(session_id: str, path: str, *, put: bool) -> tuple[SessionRecord, SandboxSession]:
    """The session's sandbox handle once the state and the compute let the act be served."""
    await reached_session(session_id)
    after = await newest_event_seq(session_id)
    record = await _reread(session_id)
    _refuse_by_state(record, put=put)
    if record.state == "opening":
        opened = await _waited(session_id, after, _opened_or_failed)
        if opened.event == "session.failed":
            raise ConflictError(f"session {session_id} failed to open: {opened.data.get('message')}")
        after = opened.seq or after
        record = await _reread(session_id)
    # The clock is written before the compute is read: a sleep taken after this write reads the session busy, and one
    # taken before it slept the compute this read then sees.
    if not await mark_files_act(session_id):
        raise not_yours(session_id)
    with _provider_answered(path):
        state = await compute_state(record.sandbox_session_id)
    if state != "running":
        await _wake(record, after)
        record = await _reread(session_id)
    _refuse_by_state(record, put=put)
    if record.sandbox_session_id is None:
        raise UnavailableError(f"the transfer was interrupted: session {session_id} has no compute")
    with _provider_answered(path):
        return record, await tai42_app.sandboxes.require_sandbox().get_session(record.sandbox_session_id)


@asynccontextmanager
async def _files_clock(record: SessionRecord) -> AsyncIterator[None]:
    """Write ``last_files_at`` every third of the idle limit while the transfer runs, and once when it ends."""

    async def renew() -> None:
        while True:
            await asyncio.sleep(record.idle_shutdown_seconds / 3)
            await mark_files_act(record.id)

    renewal = asyncio.create_task(renew())
    try:
        yield
    finally:
        renewal.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await renewal
        await mark_files_act(record.id)


def transfer_over_bound(limit: int) -> str:
    """The refusal of a transfer past the put-file bound ``limit``, at the door's body read and at the provider."""
    return f"the transfer exceeds TAI_SANDBOX_PUT_FILE_MAX_BYTES ({limit})"


@contextmanager
def _provider_answered(path: str) -> Iterator[None]:
    """Answer what the provider raises in an act on ``path``: a refusal by its class, a failure as the interruption.

    The outside-the-workspace, platform-path, put-bound and not-found refusals answer with the door's own texts; every
    other refusal answers with its own text under the status of its kind; a failure is the interrupted transfer.
    """
    try:
        yield
    except SandboxPathOutsideWorkspaceError as exc:
        raise BadRequestError("path leaves the workspace") from exc
    except SandboxPlatformPathError as exc:
        raise BadRequestError(f"path {path} is the platform's") from exc
    except SandboxPutFileBoundError as exc:
        raise PayloadTooLargeError(transfer_over_bound(exc.limit)) from exc
    except SandboxFileNotFoundError as exc:
        raise NotFoundError(f"{path} is not in the workspace") from exc
    except SandboxRefusedError as exc:
        raise _REFUSAL_ANSWERS[error_kind(exc)](str(exc)) from exc
    except SandboxError as exc:
        raise UnavailableError(f"the transfer was interrupted: {exc}") from exc


async def _transfer[T](record: SessionRecord, path: str, work: Awaitable[T]) -> T:
    """Run one transfer under the files clock, what the provider raises answered (:func:`_provider_answered`)."""
    async with _files_clock(record):
        with _provider_answered(path):
            return await work


async def put_session_file(session_id: str, path: str, data: bytes, *, directory: bool) -> dict[str, Any]:
    """Write ``data`` at the workspace ``path`` — with ``directory``, a tar unpacked there — and answer its size."""
    record, handle = await _served_handle(session_id, path, put=True)
    await _transfer(record, path, handle.put_file(path, data, directory=directory))
    return {"path": path, "bytes": len(data)}


@dataclass(frozen=True, slots=True)
class WorkspaceRead:
    """What a get read at a workspace path: a file's bytes, or a directory's tar rooted at its content."""

    content: bytes
    directory: bool


async def _read_path(handle: SandboxSession, path: str) -> WorkspaceRead:
    try:
        return WorkspaceRead(content=await handle.get_file(path), directory=False)
    except SandboxIsADirectoryError:
        return WorkspaceRead(content=await handle.get_file(path, directory=True), directory=True)


async def get_session_file(session_id: str, path: str) -> WorkspaceRead:
    """The workspace ``path``: a file's bytes, or a directory as a tar rooted at its content."""
    record, handle = await _served_handle(session_id, path, put=False)
    return await _transfer(record, path, _read_path(handle, path))


async def list_session_files(session_id: str, path: str) -> list[SandboxDirEntry]:
    """The entries of the workspace directory ``path``."""
    record, handle = await _served_handle(session_id, path, put=False)
    return await _transfer(record, path, handle.list_dir(path))


__all__ = ["WorkspaceRead", "get_session_file", "list_session_files", "put_session_file", "transfer_over_bound"]
