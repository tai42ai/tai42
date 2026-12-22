"""A fixture :class:`~tai42_contract.storage.Storage` backend with a deliberately
distinct on-disk layout — the e2e "storage provider #2".

It exists to prove the storage-axis switch actually switches: its bytes land in a
layout unlike tai42-storage-local's, so a read-back through the wrong variant's
layout finds nothing. A manifest activates it by naming this module in
``storage_module`` (an import side-effect registers the class); the storage root
comes from ``E2E_FIXTURE_STORAGE_ROOT_PATH``.

Layout: every object ``<path>`` is stored at ``<root>/objects/<path>`` with the
:data:`_HEADER` bytes prepended, so BOTH the directory shape and the leading file
bytes differ from tai42-storage-local's raw ``<root>/<path>``. An upload is seen whole: it is
written to a new file under ``<root>/partial``, outside the objects, then renamed over its object.

Binary-native, like any filesystem backend: ``load_bytes`` / ``upload_bytes`` store
the payload bytes verbatim after the header, and the text surface is UTF-8 on top
of them. (The contract's text-bridge defaults would STRICT-decode UTF-8 and so
could not hold arbitrary bytes.) ``stat`` answers the payload size (the header
excluded) and infers the content type from the path suffix — the filesystem stores
no content-type metadata; ``load_object`` answers the payload with that inferred type
in one file read. ``load_range`` reads the payload window after the header. ``list``
of a directory walks only that directory's subtree.
"""

from __future__ import annotations

import asyncio
import logging
import mimetypes
import os
import uuid
from pathlib import Path
from typing import BinaryIO

from pydantic import Field
from pydantic_settings import SettingsConfigDict
from tai42_contract.app import tai42_app
from tai42_contract.storage import ObjectStat, Storage, StoredObject, directory_prefix
from tai42_kit.settings import TaiBaseSettings, settings_cache

logger = logging.getLogger(__name__)

# The subtree every object lives under, and the byte header stamped on each stored file —
# together a layout distinct from the local backend's raw ``<root>/<path>``, so the
# storage-variant read-back helper (which reads the file directly) must know THIS format.
_OBJECTS_SUBDIR = "objects"
_PARTIAL_SUBDIR = "partial"
_HEADER = b"E2E-FIXTURE-STORAGE-V1\n"


class FixtureStorageSettings(TaiBaseSettings):
    model_config = SettingsConfigDict(env_prefix="E2E_FIXTURE_STORAGE_")

    root_path: str = Field(
        default="./e2e-fixture-storage", description="Directory the test storage backend keeps its files under."
    )


@settings_cache
def fixture_storage_settings() -> FixtureStorageSettings:
    return FixtureStorageSettings()


def _root() -> Path:
    return Path(fixture_storage_settings().root_path)


def _resolve(path: str) -> Path:
    """Resolve ``path`` under ``<root>/objects``, refusing an escape with a
    path-boundary check (not a string prefix)."""
    base = (_root() / _OBJECTS_SUBDIR).resolve()
    target = (base / path).resolve()
    if not target.is_relative_to(base):
        raise ValueError(f"Path {path} is outside the storage root")
    return target


def _object_file(path: str) -> Path:
    """The stored file of the object at ``path``.

    A path naming no regular file — nothing, a directory, a path under a file — is
    ``FileNotFoundError`` naming ``path``.
    """
    target = _resolve(path)
    if not target.is_file():
        raise FileNotFoundError(f"Object not found: {path}")
    return target


def _open_payload(path: str) -> BinaryIO:
    """Open the stored file for ``path`` positioned at its payload, after the checked header.

    A path naming no object is ``FileNotFoundError``; a file without the header raises.
    """
    handle = _object_file(path).open("rb")
    if handle.read(len(_HEADER)) != _HEADER:
        handle.close()
        raise ValueError(f"Object {path} is not in the fixture-storage format")
    return handle


@tai42_app.storage.register_storage
class FixtureStorage(Storage):
    async def load_bytes(self, path: str) -> bytes:
        def _read() -> bytes:
            with _open_payload(path) as handle:
                return handle.read()

        return await asyncio.to_thread(_read)

    async def load_object(self, path: str) -> StoredObject:
        content_type, _ = mimetypes.guess_type(path)
        return StoredObject(data=await self.load_bytes(path), content_type=content_type)

    async def upload_bytes(self, path: str, data: bytes, content_type: str | None = None) -> None:
        # The filesystem keeps no MIME metadata, so ``content_type`` is accepted for
        # contract parity but not stored; ``stat`` re-infers it from the path suffix.
        def _write() -> None:
            target = _resolve(path)
            target.parent.mkdir(parents=True, exist_ok=True)
            partials = _root() / _PARTIAL_SUBDIR
            partials.mkdir(parents=True, exist_ok=True)
            partial = partials / uuid.uuid4().hex
            try:
                with partial.open("xb") as handle:
                    handle.write(_HEADER + data)
                os.replace(partial, target)
            except BaseException as exc:
                # Absent once the rename moved it, or where its open failed.
                try:
                    partial.unlink(missing_ok=True)
                except OSError as removal_error:
                    raise removal_error from exc
                raise

        await asyncio.to_thread(_write)
        logger.info("Wrote bytes to fixture storage: %s", path)

    async def stat(self, path: str) -> ObjectStat:
        def _size() -> int:
            with _open_payload(path) as handle:
                return os.fstat(handle.fileno()).st_size - len(_HEADER)

        size = await asyncio.to_thread(_size)
        content_type, _ = mimetypes.guess_type(path)
        return ObjectStat(content_type=content_type, size=size)

    async def load_range(self, path: str, start: int, length: int) -> bytes:
        if length == 0:
            return b""

        def _read_range() -> bytes:
            with _open_payload(path) as handle:
                handle.seek(start, os.SEEK_CUR)
                return handle.read(length)

        return await asyncio.to_thread(_read_range)

    async def load(self, path: str) -> str:
        return (await self.load_bytes(path)).decode("utf-8")

    async def upload(self, path: str, content: str) -> None:
        await self.upload_bytes(path, content.encode("utf-8"))

    async def list(self, directory: str | None = None) -> list[str]:
        def _walk() -> list[str]:
            base = (_root() / _OBJECTS_SUBDIR).resolve()
            start = base if directory is None else _resolve(directory_prefix(directory).rstrip("/"))
            if directory is not None and start == base:
                raise ValueError(f"Directory {directory} resolves to the storage root")
            if not start.is_dir():
                return []
            return [p.relative_to(base).as_posix() for p in start.rglob("*") if p.is_file()]

        return await asyncio.to_thread(_walk)

    async def delete(self, path: str) -> None:
        def _delete() -> None:
            target = _object_file(path)
            try:
                target.unlink()
            except FileNotFoundError as e:
                raise FileNotFoundError(f"Object not found: {path}") from e

        await asyncio.to_thread(_delete)
        logger.info("Deleted object from fixture storage: %s", path)
