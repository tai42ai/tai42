"""In-memory storage providers: one holding text, one holding bytes, on a base that types an object by its path."""

from __future__ import annotations

import builtins
import mimetypes

from tai42_contract.storage import ObjectStat, Storage

from .listing import keys_under


class PathTypedStorage(Storage):
    """A provider whose ``stat`` types an object by its path's extension and whose ``load_range`` slices
    ``load_bytes``."""

    async def stat(self, path: str) -> ObjectStat:
        content_type, _ = mimetypes.guess_type(path)
        return ObjectStat(content_type=content_type, size=len(await self.load_bytes(path)))

    async def load_range(self, path: str, start: int, length: int) -> bytes:
        return (await self.load_bytes(path))[start : start + length]


class InMemoryStorage[T](PathTypedStorage):
    """``items`` maps each path to its stored object. Reading or deleting a missing path raises
    ``FileNotFoundError``."""

    def __init__(self, items: dict[str, T] | None = None) -> None:
        self.items: dict[str, T] = dict(items or {})

    def stored(self, path: str) -> T:
        try:
            return self.items[path]
        except KeyError as exc:
            raise FileNotFoundError(path) from exc

    async def list(self, directory: str | None = None) -> builtins.list[str]:
        return keys_under(sorted(self.items), directory)

    async def delete(self, path: str) -> None:
        self.stored(path)
        del self.items[path]


class InMemoryTextStorage(InMemoryStorage[str]):
    """Each path's text."""

    async def load(self, path: str) -> str:
        return self.stored(path)

    async def upload(self, path: str, content: str) -> None:
        self.items[path] = content


class InMemoryBytesStorage(InMemoryStorage[bytes]):
    """Each path's bytes, as a binary-native backend keeps them: ``load`` decodes them strictly as UTF-8, and
    ``content_types`` holds the type an ``upload_bytes`` tagged, which ``stat`` answers over the path's."""

    def __init__(self, items: dict[str, bytes] | None = None) -> None:
        super().__init__(items)
        self.content_types: dict[str, str] = {}

    @classmethod
    def of_texts(cls, texts: dict[str, str]) -> InMemoryBytesStorage:
        """A store holding each text as its UTF-8 bytes."""
        return cls({path: text.encode("utf-8") for path, text in texts.items()})

    async def load_bytes(self, path: str) -> bytes:
        return self.stored(path)

    async def load(self, path: str) -> str:
        return (await self.load_bytes(path)).decode("utf-8")

    async def upload(self, path: str, content: str) -> None:
        await self.upload_bytes(path, content.encode("utf-8"))

    async def upload_bytes(self, path: str, data: bytes, content_type: str | None = None) -> None:
        self.items[path] = data
        if content_type is None:
            self.content_types.pop(path, None)
        else:
            self.content_types[path] = content_type

    async def delete(self, path: str) -> None:
        await super().delete(path)
        self.content_types.pop(path, None)

    async def stat(self, path: str) -> ObjectStat:
        path_typed = await super().stat(path)
        if path not in self.content_types:
            return path_typed
        return ObjectStat(content_type=self.content_types[path], size=path_typed.size)
