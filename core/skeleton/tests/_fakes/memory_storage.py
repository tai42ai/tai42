"""In-memory storage providers, one per backend kind of the contract: a text backend that stores no metadata and
a bytes backend that stores each object's type."""

from __future__ import annotations

import builtins
import mimetypes
from abc import abstractmethod
from typing import Self

from tai42_contract.storage import ObjectStat, Storage, StoredObject

from .listing import keys_under


class InMemoryStorage[T](Storage):
    """``items`` maps each path to its stored object. ``calls`` holds one entry per read or listing call, in call
    order: ``("load", path)``, ``("load_bytes", path)``, ``("load_range", path, start, length)``,
    ``("stat", path)``, ``("load_object", path)``, ``("list", directory)``. Every read takes its object through
    ``read_stored``. Reading or deleting a missing path raises ``FileNotFoundError``."""

    def __init__(self, items: dict[str, T] | None = None) -> None:
        self.items: dict[str, T] = dict(items or {})
        self.calls: list[tuple] = []

    def stored(self, path: str) -> T:
        try:
            return self.items[path]
        except KeyError as exc:
            raise FileNotFoundError(path) from exc

    def stored_bytes(self, path: str) -> bytes:
        return self.encoded(self.stored(path))

    async def read_stored(self, path: str) -> T:
        """The object a read of ``path`` answers."""
        return self.stored(path)

    @abstractmethod
    def encoded(self, stored: T) -> bytes:
        """The bytes of a stored object."""

    @abstractmethod
    def decoded(self, stored: T) -> str:
        """The text of a stored object."""

    @abstractmethod
    def stored_type(self, path: str) -> str | None:
        """The content type ``stat`` answers for the object held at ``path``."""

    async def load(self, path: str) -> str:
        self.calls.append(("load", path))
        return self.decoded(await self.read_stored(path))

    async def load_bytes(self, path: str) -> bytes:
        self.calls.append(("load_bytes", path))
        return self.encoded(await self.read_stored(path))

    async def load_range(self, path: str, start: int, length: int) -> bytes:
        self.calls.append(("load_range", path, start, length))
        return self.encoded(await self.read_stored(path))[start : start + length]

    async def stat(self, path: str) -> ObjectStat:
        self.calls.append(("stat", path))
        data = self.encoded(await self.read_stored(path))
        return ObjectStat(content_type=self.stored_type(path), size=len(data))

    async def load_object(self, path: str) -> StoredObject:
        self.calls.append(("load_object", path))
        data = self.encoded(await self.read_stored(path))
        return StoredObject(data=data, content_type=self.stored_type(path))

    async def list(self, directory: str | None = None) -> builtins.list[str]:
        self.calls.append(("list", directory))
        return keys_under(sorted(self.items), directory)

    async def delete(self, path: str) -> None:
        self.stored(path)
        del self.items[path]


class InMemoryTextStorage(InMemoryStorage[str]):
    """Each path's text, as a backend that stores no metadata keeps it: ``stat`` types an object by its path, and
    bytes cross the contract's text bridge (UTF-8 out, a strict UTF-8 decode in)."""

    @classmethod
    def sharing(cls, items: dict[str, str]) -> Self:
        """A store holding ``items`` itself, uncopied, so its every read, upload and delete acts on that mapping."""
        storage = cls()
        storage.items = items
        return storage

    def encoded(self, stored: str) -> bytes:
        return stored.encode("utf-8")

    def decoded(self, stored: str) -> str:
        return stored

    def stored_type(self, path: str) -> str | None:
        content_type, _ = mimetypes.guess_type(path)
        return content_type

    async def upload(self, path: str, content: str) -> None:
        self.items[path] = content


class InMemoryBytesStorage(InMemoryStorage[bytes]):
    """Each path's bytes and the type staged with them, as a metadata-bearing backend keeps them: ``stat`` and
    ``load_object`` answer the stored type alone, ``None`` where none was staged, and ``load`` decodes the bytes
    strictly as UTF-8. ``content_types`` holds each staged type."""

    def __init__(self, items: dict[str, bytes] | None = None) -> None:
        super().__init__(items)
        self.content_types: dict[str, str] = {}

    @classmethod
    def of_texts(cls, texts: dict[str, str]) -> Self:
        """A store holding each text as its UTF-8 bytes."""
        return cls({path: text.encode("utf-8") for path, text in texts.items()})

    def put(self, path: str, data: bytes, content_type: str | None = None) -> None:
        """Stage ``data`` at ``path`` with ``content_type``."""
        self.items[path] = data
        if content_type is None:
            self.content_types.pop(path, None)
        else:
            self.content_types[path] = content_type

    def stored_objects(self) -> dict[str, StoredObject]:
        """Each held path's bytes and stored type."""
        return {path: StoredObject(data=data, content_type=self.stored_type(path)) for path, data in self.items.items()}

    def encoded(self, stored: bytes) -> bytes:
        return stored

    def decoded(self, stored: bytes) -> str:
        return stored.decode("utf-8")

    def stored_type(self, path: str) -> str | None:
        return self.content_types.get(path)

    async def upload(self, path: str, content: str) -> None:
        self.put(path, content.encode("utf-8"))

    async def upload_bytes(self, path: str, data: bytes, content_type: str | None = None) -> None:
        self.put(path, data, content_type)

    async def delete(self, path: str) -> None:
        await super().delete(path)
        self.content_types.pop(path, None)
