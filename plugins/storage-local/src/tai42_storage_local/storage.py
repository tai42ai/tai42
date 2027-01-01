"""Local-filesystem :class:`~tai42_contract.storage.Storage` backend.

Builds a stateless :class:`~tai42_storage_local.driver.AsyncLocalDriver` per call
from cached settings, so a live-reloaded root path takes effect on the next call;
every call that reaches the store refuses until ``STORAGE_LOCAL_ROOT_PATH`` is set, and the
store names it as missing.
"""

from __future__ import annotations

import logging
import mimetypes
from typing import Final, override

from tai42_contract.app import tai42_app
from tai42_contract.storage import ObjectStat, Storage, StoredObject
from tai42_kit.settings import NotConfiguredError

from tai42_storage_local.driver import AsyncLocalDriver
from tai42_storage_local.settings import storage_settings

logger = logging.getLogger(__name__)

_ROOT_PATH_VAR: Final = "STORAGE_LOCAL_ROOT_PATH"


def _root_path() -> str:
    """The configured storage root; raises a clear config error when unset."""
    root_path = storage_settings().root_path
    if root_path is None:
        raise NotConfiguredError(
            f"local storage is not configured: set {_ROOT_PATH_VAR} to the storage root directory."
        )
    return root_path


# Importing this module registers LocalStorage in the storage provider registry.
@tai42_app.storage.register_storage
class LocalStorage(Storage):
    """The local-filesystem :class:`~tai42_contract.storage.Storage` implementation."""

    def _driver(self) -> AsyncLocalDriver:
        settings = storage_settings()
        return AsyncLocalDriver(root_path=_root_path(), create_dirs=settings.create_dirs)

    def missing_settings(self) -> tuple[str, ...]:
        """``STORAGE_LOCAL_ROOT_PATH`` while the root is unset."""
        return () if storage_settings().root_path is not None else (_ROOT_PATH_VAR,)

    async def load(self, path: str) -> str:
        """Read the text object at ``path``, raising ``FileNotFoundError`` on a miss."""
        try:
            return await self._driver().read_file(path)
        except FileNotFoundError as e:
            # Re-raise with the relative path so the absolute root isn't leaked.
            raise FileNotFoundError(f"Object not found: {path}") from e

    async def list(self, directory: str | None = None) -> list[str]:
        """Every object path in the store, or only those beneath ``directory``, walking only that subtree."""
        return await self._driver().list_recursive(directory)

    async def upload(self, path: str, content: str) -> None:
        """Write ``content`` as the text object at ``path``."""
        await self._driver().write_file(path, content)
        logger.info("Wrote object to local storage: %s", path)

    async def delete(self, path: str) -> None:
        """Delete the object at ``path``, raising ``FileNotFoundError`` on a miss."""
        try:
            await self._driver().delete_file(path)
        except FileNotFoundError as e:
            raise FileNotFoundError(f"Object not found: {path}") from e
        logger.info("Deleted object from local storage: %s", path)

    async def load_bytes(self, path: str) -> bytes:
        """Read the binary object at ``path``, raising ``FileNotFoundError`` on a miss."""
        try:
            return await self._driver().read_bytes(path)
        except FileNotFoundError as e:
            raise FileNotFoundError(f"Object not found: {path}") from e

    async def load_object(self, path: str) -> StoredObject:
        """The bytes at ``path`` with the content type :meth:`stat` infers from the path, in one file read."""
        data = await self.load_bytes(path)
        content_type, _ = mimetypes.guess_type(path)
        return StoredObject(data=data, content_type=content_type)

    @override
    async def upload_bytes(self, path: str, data: bytes, content_type: str | None = None) -> None:
        """Write ``data`` as the binary object at ``path`` (``content_type`` is accepted but not stored)."""
        # Local filesystem stores no MIME metadata; content_type is accepted for
        # contract parity but not stored.
        await self._driver().write_bytes(path, data)
        logger.info("Wrote bytes to local storage: %s", path)

    async def stat(self, path: str) -> ObjectStat:
        """The file's byte size and its path-inferred content type, raising ``FileNotFoundError`` on a miss.

        The filesystem stores no MIME metadata, so the content type is guessed from the
        path; a directory is not an object.
        """
        try:
            size = await self._driver().stat_size(path)
        except FileNotFoundError as e:
            raise FileNotFoundError(f"Object not found: {path}") from e
        content_type, _ = mimetypes.guess_type(path)
        return ObjectStat(content_type=content_type, size=size)

    async def load_range(self, path: str, start: int, length: int) -> bytes:
        """At most ``length`` bytes of ``path`` from ``start``, raising ``FileNotFoundError`` on a miss.

        ``b""`` for ``length == 0`` (no file is opened) and for a start at or past the end.
        """
        if length == 0:
            return b""
        try:
            return await self._driver().read_range(path, start, length)
        except FileNotFoundError as e:
            raise FileNotFoundError(f"Object not found: {path}") from e
