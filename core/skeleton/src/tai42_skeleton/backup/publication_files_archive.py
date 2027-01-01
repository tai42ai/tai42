"""The archive of the published files: one tar entry per object of the publications' place, at the object's key.

Both ways go object by object, so no more than one object is in memory at a time.
"""

from __future__ import annotations

import io
import logging
import shutil
import tarfile
from collections.abc import AsyncGenerator, AsyncIterator, Buffer
from tarfile import (
    EOFHeaderError,  # pyright: ignore[reportAttributeAccessIssue] the stubs leave it out
    HeaderError,
    ReadError,
    TarFile,
)
from typing import IO, Final, Self, cast

from anyio import from_thread, to_thread
from pydantic import BaseModel, Field
from tai42_contract.storage import Storage, StoragePathConflictError, canonical_store_key, directory_prefix
from tai42_kit.sandbox.tar_stream import END_BLOCK

from tai42_skeleton.backup.registry import BackupMode
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.operations.limits.defaults import person_settings_defaults
from tai42_skeleton.storage.own_door_places import PUBLICATIONS_PLACE

logger = logging.getLogger(__name__)

_PIECE_BYTES: Final = 1024 * 1024
_KEY_PREFIX: Final = directory_prefix(PUBLICATIONS_PLACE.directory)


class PublicationFilesReport(BaseModel):
    """What an import did: the entries written, those whose object stood and was left, and each refusal."""

    written: int = 0
    skipped: int = 0
    refused: list[str] = Field(default_factory=list[str])


# -- export ------------------------------------------------------------------


async def publication_files_archive(store: Storage) -> AsyncGenerator[bytes]:
    """The archive of every object of the publications' place, listed before the first byte is asked for."""
    return _archive_of(store, sorted(await store.list(PUBLICATIONS_PLACE.directory)))


async def _archive_of(store: Storage, keys: list[str]) -> AsyncGenerator[bytes]:
    for key in keys:
        async for piece in _entry_of(store, key):
            yield piece
    yield END_BLOCK * 2


async def _entry_of(store: Storage, key: str) -> AsyncGenerator[bytes]:
    """The entry of the object at ``key``: nothing, logged, where it was deleted since the listing."""
    try:
        data = await store.load_bytes(key)
    except FileNotFoundError:
        logger.warning("the archive of the published files left out %r: it was deleted since the listing", key)
        return
    header = tarfile.TarInfo(key)
    header.size = len(data)
    yield header.tobuf(tarfile.PAX_FORMAT)
    for start in range(0, len(data), _PIECE_BYTES):
        yield data[start : start + _PIECE_BYTES]
    if unfilled := -len(data) % tarfile.BLOCKSIZE:
        yield tarfile.NUL * unfilled


# -- import ------------------------------------------------------------------


class _EntryRefusedError(Exception):
    """An entry the import does not write, with the reason."""


async def import_publication_files(
    store: Storage, body: AsyncIterator[bytes], mode: BackupMode
) -> PublicationFilesReport:
    """Write each entry of the archive ``body`` at its key; ``skip`` leaves an object that stands.

    A refused entry's bytes are passed over and the rest is written. A body that is no whole archive is a
    :class:`BadRequestError`; the entries before the fault stay written.
    """
    report = PublicationFilesReport()
    try:
        with await to_thread.run_sync(_opened, body) as archive:
            while (entry := await to_thread.run_sync(archive.next)) is not None:
                await _import_entry(store, archive, entry, mode, report)
    except tarfile.TarError as exc:
        raise BadRequestError(f"the body is not a whole tar archive: {exc}") from exc
    return report


async def _import_entry(
    store: Storage, archive: TarFile, entry: tarfile.TarInfo, mode: BackupMode, report: PublicationFilesReport
) -> None:
    try:
        _check_entry(entry)
        if mode == "skip" and await _stands(store, entry.name):
            report.skipped += 1
            return
        await _write_object(store, entry.name, await to_thread.run_sync(_data_of, archive, entry))
    except _EntryRefusedError as refused:
        report.refused.append(f"{entry.name!r}: {refused}")
    else:
        report.written += 1


def _check_entry(entry: tarfile.TarInfo) -> None:
    """Refuse an ``entry`` that is no object of the publications' place, by its header alone."""
    if not entry.name.startswith(_KEY_PREFIX):
        raise _EntryRefusedError(f"it is not under {_KEY_PREFIX!r}")
    try:
        canonical_store_key(entry.name)
    except ValueError as exc:
        raise _EntryRefusedError(str(exc)) from exc
    if not entry.isreg():
        raise _EntryRefusedError("it is not a file")
    largest = person_settings_defaults().publications_max_version_bytes
    if entry.size > largest:
        raise _EntryRefusedError(f"its {entry.size} bytes are over TAI_PUBLICATIONS_MAX_VERSION_BYTES ({largest})")


async def _write_object(store: Storage, key: str, data: bytes) -> None:
    try:
        await store.upload_bytes(key, data)
    except (ValueError, StoragePathConflictError) as exc:
        raise _EntryRefusedError(str(exc)) from exc


async def _stands(store: Storage, key: str) -> bool:
    try:
        await store.stat(key)
    except FileNotFoundError:
        return False
    return True


# -- the tar, read in a worker thread ----------------------------------------


class _BodyFile(io.RawIOBase):
    """An async body as the file a worker thread reads, each chunk awaited on the event loop."""

    def __init__(self, body: AsyncIterator[bytes]) -> None:
        self._chunks = body
        self._unread = memoryview(b"")

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Buffer, /) -> int:
        while not self._unread:
            chunk = from_thread.run(self._next_chunk)
            if chunk is None:
                return 0
            self._unread = memoryview(chunk)
        into = memoryview(buffer)
        taken = min(len(into), len(self._unread))
        into[:taken] = self._unread[:taken]
        self._unread = self._unread[taken:]
        return taken

    async def _next_chunk(self) -> bytes | None:
        return await anext(self._chunks, None)


class _StrictHeader(tarfile.TarInfo):
    """A header of an archive that ends at its end mark alone: one missing, cut or damaged raises ``ReadError``."""

    @classmethod
    def fromtarfile(cls, tarfile: TarFile) -> Self:
        try:
            return super().fromtarfile(tarfile)
        except EOFHeaderError:
            raise
        except HeaderError as exc:
            raise ReadError(str(exc)) from exc


def _opened(body: AsyncIterator[bytes]) -> TarFile:
    archive = tarfile.open(fileobj=_BodyFile(body), mode="r|", tarinfo=_StrictHeader)  # noqa: SIM115 its caller closes it
    # Keeps no header of an entry already read.
    archive.stream = True
    return archive


def _data_of(archive: TarFile, entry: tarfile.TarInfo) -> bytes:
    data = io.BytesIO()
    # A file's entry always has its bytes.
    shutil.copyfileobj(cast(IO[bytes], archive.extractfile(entry)), data, _PIECE_BYTES)
    return data.getvalue()


__all__ = ["PublicationFilesReport", "import_publication_files", "publication_files_archive"]
