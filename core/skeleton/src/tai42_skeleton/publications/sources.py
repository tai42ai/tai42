"""What a publish takes: the contents of one folder, or one file, copied whole from a session, storage or an upload.

A folder's files stand at their paths below it, a file at its name; where it lay in its source is never a part of
those paths. Every refusal, the one of the person's limit on a version among them, comes before anything is written.
"""

from __future__ import annotations

import asyncio
import io
import posixpath
import tarfile
from collections.abc import Callable, Coroutine, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import PurePosixPath
from typing import Any, Final

from tai42_contract.ownership import OwnershipAct, RecordOutOfReachError
from tai42_contract.publications import (
    PublicationSource,
    PublicationVersionBody,
    PublishedFiles,
    SessionSource,
    StoredSource,
    UploadSource,
)
from tai42_contract.sandbox import SandboxFileNotFoundError
from tai42_contract.sandbox.models import PreparedEnvironment
from tai42_contract.sessions import SessionRecord
from tai42_contract.storage import canonical_store_key, directory_prefix
from tai42_kit.sandbox import sandbox_settings
from tai42_kit.sessions.credentials import WORKSPACE_ROOT
from tai42_kit.template.concurrent_faults import faults_as_themselves

from tai42_skeleton.operations.errors import BadRequestError, ConflictError, NotFoundError, PayloadTooLargeError
from tai42_skeleton.operations.sessions.session_files import WorkspaceRead, get_session_file
from tai42_skeleton.operations.sessions.session_views import reached_session
from tai42_skeleton.operations.storage_provider import require_storage_provider
from tai42_skeleton.ownership.check import records_in_reach
from tai42_skeleton.publications.bodies import APP_KIND
from tai42_skeleton.publications.places import app_archive_key, version_file_key
from tai42_skeleton.sessions.actor.inbox import INBOX
from tai42_skeleton.sessions.ended import state_read
from tai42_skeleton.sessions.kind_registry import installed_kind
from tai42_skeleton.sessions.pinned_template import held_template_at
from tai42_skeleton.storage.ownership import reached_file, stored_file_ownership
from tai42_skeleton.storage.stored_files import store_refusal_as_bad_request

_APP_FROM_A_SESSION: Final = "an app is published from a session"


@dataclass(frozen=True)
class TakenContent:
    """The content one publish took: where from, its measure, and its bytes.

    ``files`` are a ``files`` version's, by their paths. An app's bytes are ``archive``, the tar of its folder, and
    ``environment`` is what its session was prepared with.
    """

    source: PublicationSource
    measure: PublishedFiles
    files: dict[str, bytes]
    archive: bytes | None = None
    environment: PreparedEnvironment | None = None

    def objects(self, body: PublicationVersionBody) -> dict[str, bytes]:
        """The storage objects of the version ``body`` describes, by their keys."""
        if body.preview is None:
            raise ValueError("a version with content carries a preview token")
        if self.archive is not None:
            return {app_archive_key(body.store, body.preview): self.archive}
        return {version_file_key(body.store, body.preview, path): data for path, data in self.files.items()}


@dataclass(frozen=True)
class UploadedFile:
    """One file sent in a publish request: its path below the folder chosen, its size, and the read of its bytes."""

    path: str
    size: int
    read: Callable[[], Coroutine[Any, Any, bytes]]


async def in_flight_together[T](acts: Iterable[Coroutine[Any, Any, T]]) -> list[T]:
    """Run ``acts`` at once and answer their results in order; the first failure ends the others and is raised."""
    with faults_as_themselves():
        async with asyncio.TaskGroup() as group:
            tasks = [group.create_task(act) for act in acts]
    return [task.result() for task in tasks]


def _refuse_over(limit: int, size: int) -> None:
    if size > limit:
        raise PayloadTooLargeError(f"the files are {size} bytes; a version may be at most {limit}")


def _content_of(source: PublicationSource, files: dict[str, bytes]) -> TakenContent:
    measure = PublishedFiles(count=len(files), bytes=sum(len(data) for data in files.values()))
    return TakenContent(source, measure, files)


def _path_below_the_workspace(path: str) -> str:
    """``path``, relative to the workspace or absolute, as a path below it; the workspace and its inbox are refused."""
    below = posixpath.relpath(posixpath.join(WORKSPACE_ROOT, path), WORKSPACE_ROOT)
    if below in (".", "..") or PurePosixPath(below).parts[0] == INBOX:
        raise BadRequestError("a session's workspace is not published: pick a folder or a file of your work in it")
    return below


async def _environment_of(record: SessionRecord) -> PreparedEnvironment:
    """The environment the session's kind gives for the template version the session runs."""
    installed = installed_kind(record.kind)
    if installed is None:
        raise ConflictError(f"kind {record.kind} is not installed")
    return installed.kind.environment(await held_template_at(record.agent, record.agent_version))


async def _read_workspace(session_id: str, path: str) -> WorkspaceRead:
    try:
        return await get_session_file(session_id, path)
    except NotFoundError as exc:
        if isinstance(exc.__cause__, SandboxFileNotFoundError):
            raise NotFoundError(f"nothing at {path} in the session's workspace") from exc
        raise


def _file_bytes(archive: tarfile.TarFile, member: tarfile.TarInfo) -> bytes:
    """The bytes of ``member``, a link's those of the file of the folder it leads to; any other is refused."""
    try:
        content = archive.extractfile(member)
    except (KeyError, RecursionError):
        content = None
    if content is None:
        raise BadRequestError(f"{posixpath.normpath(member.name)} is not a file, nor a link to a file of the folder")
    return content.read()


def _files_of_tar(tar: bytes) -> dict[str, bytes]:
    with tarfile.open(fileobj=io.BytesIO(tar), mode="r:") as archive:
        return {
            posixpath.normpath(member.name): _file_bytes(archive, member)
            for member in archive.getmembers()
            if not member.isdir()
        }


def _measure_of_tar(tar: bytes) -> PublishedFiles:
    with tarfile.open(fileobj=io.BytesIO(tar), mode="r:") as archive:
        sizes = [member.size for member in archive.getmembers() if not member.isdir()]
    return PublishedFiles(count=len(sizes), bytes=sum(sizes))


async def _app_content(source: SessionSource, read: WorkspaceRead, record: SessionRecord, limit: int) -> TakenContent:
    if not read.directory:
        raise BadRequestError("an app is published from a folder: put the app in a folder and publish that")
    # The archive is the object stored, and is never smaller than the files in it.
    _refuse_over(limit, len(read.content))
    bound = sandbox_settings().put_file_max_bytes
    if len(read.content) > bound:
        raise PayloadTooLargeError(
            f"the folder is {len(read.content)} bytes; an app may be at most TAI_SANDBOX_PUT_FILE_MAX_BYTES, {bound}"
        )
    measure = await asyncio.to_thread(_measure_of_tar, read.content)
    return TakenContent(source, measure, {}, archive=read.content, environment=await _environment_of(record))


async def take_from_session(session_id: str, path: str, *, kind: str, limit: int) -> TakenContent:
    """The folder or the file at ``path`` of the caller's session, its compute woken where it is asleep."""
    below = _path_below_the_workspace(path)
    record = await reached_session(session_id)
    if state_read(record, datetime.now(UTC)) in {"closing", "closed"}:
        raise ConflictError("the session is closed")
    read = await _read_workspace(session_id, below)
    source = SessionSource(session=record.id, agent=record.agent, agent_version=record.agent_version, path=below)
    if kind == APP_KIND:
        return await _app_content(source, read, record, limit)
    if read.directory:
        files = await asyncio.to_thread(_files_of_tar, read.content)
    else:
        files = {PurePosixPath(below).name: read.content}
    content = _content_of(source, files)
    _refuse_over(limit, content.measure.bytes)
    return content


def _no_stored_file(stored: str) -> NotFoundError:
    return NotFoundError(f"no stored file at {stored}")


async def _stored_ids(stored: str) -> dict[str, str]:
    """The stored files the caller reads at ``stored``, a file's id or a folder, each id by its path in the version."""
    try:
        await reached_file(stored, OwnershipAct.READ)
    except RecordOutOfReachError:
        async with store_refusal_as_bad_request():
            prefix = directory_prefix(stored)
        under = await records_in_reach(await stored_file_ownership().read_under(prefix))
        if not under:
            raise _no_stored_file(stored) from None
        return {resource_id.removeprefix(prefix): resource_id for resource_id, _ in under}
    return {PurePosixPath(stored).name: stored}


async def take_from_storage(stored: str, *, kind: str, limit: int) -> TakenContent:
    """The stored file ``stored``, or every stored file the caller reads under the folder ``stored``."""
    if kind == APP_KIND:
        raise BadRequestError(_APP_FROM_A_SESSION)
    ids = await _stored_ids(stored)
    provider = require_storage_provider()
    try:
        stats = await in_flight_together(provider.stat(resource_id) for resource_id in ids.values())
        _refuse_over(limit, sum(stat.size for stat in stats))
        contents = await in_flight_together(provider.load_bytes(resource_id) for resource_id in ids.values())
    except FileNotFoundError as exc:
        raise _no_stored_file(stored) from exc
    return _content_of(StoredSource(stored=stored), dict(zip(ids, contents, strict=True)))


def _sent_paths(files: Sequence[UploadedFile]) -> list[str]:
    """The path of each of ``files``; two at one path, or one at a folder of another's, are refused.

    A form sends a ``"`` in a file's name as ``%22``.
    """
    paths = [file.path.replace("%22", '"') for file in files]
    taken: set[str] = set()
    for path in paths:
        try:
            canonical_store_key(path)
        except ValueError as exc:
            raise BadRequestError(f"{path!r} is not the path of a file below a folder") from exc
        if path in taken:
            raise BadRequestError(f"two files are sent at {path}")
        taken.add(path)
    folders = {str(folder) for path in paths for folder in PurePosixPath(path).parents}
    for path in paths:
        if path in folders:
            raise BadRequestError(f"{path} is sent as a file and as a folder of files")
    return paths


async def take_upload(files: Sequence[UploadedFile], *, kind: str, limit: int) -> TakenContent:
    """The ``files`` sent in the request itself, however many."""
    if kind == APP_KIND:
        raise BadRequestError(_APP_FROM_A_SESSION)
    if not files:
        raise BadRequestError("upload at least one file")
    paths = _sent_paths(files)
    _refuse_over(limit, sum(file.size for file in files))
    contents = [await file.read() for file in files]
    return _content_of(UploadSource(), dict(zip(paths, contents, strict=True)))


__all__ = [
    "TakenContent",
    "UploadedFile",
    "in_flight_together",
    "take_from_session",
    "take_from_storage",
    "take_upload",
]
