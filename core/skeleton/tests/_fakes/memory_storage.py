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


class InMemoryTextStorage(PathTypedStorage):
    """``items`` maps each path to its text. Reading a missing path raises ``FileNotFoundError``; deleting one
    is a no-op."""

    def __init__(self, items: dict[str, str] | None = None) -> None:
        self.items: dict[str, str] = dict(items or {})

    async def load(self, path: str) -> str:
        try:
            return self.items[path]
        except KeyError as exc:
            raise FileNotFoundError(path) from exc

    async def list(self, directory: str | None = None) -> builtins.list[str]:
        return keys_under(sorted(self.items), directory)

    async def upload(self, path: str, content: str) -> None:
        self.items[path] = content

    async def delete(self, path: str) -> None:
        self.items.pop(path, None)


class InMemoryBytesStorage(PathTypedStorage):
    """``items`` maps each path to its bytes; ``load`` decodes them strictly as UTF-8. Reading a missing path
    raises ``FileNotFoundError``; deleting one is a no-op."""

    def __init__(self, items: dict[str, bytes] | None = None) -> None:
        self.items: dict[str, bytes] = dict(items or {})

    async def load_bytes(self, path: str) -> bytes:
        try:
            return self.items[path]
        except KeyError as exc:
            raise FileNotFoundError(path) from exc

    async def load(self, path: str) -> str:
        return (await self.load_bytes(path)).decode("utf-8")

    async def list(self, directory: str | None = None) -> builtins.list[str]:
        return keys_under(sorted(self.items), directory)

    async def upload(self, path: str, content: str) -> None:
        self.items[path] = content.encode("utf-8")

    async def delete(self, path: str) -> None:
        self.items.pop(path, None)
