"""An in-memory storage provider that answers ``stat`` from the ids it holds and records each one."""

from __future__ import annotations

from tai42_contract.storage import ObjectStat, Storage


class StatStorage(Storage):
    """Holds ``{id: (bytes, content_type)}`` and appends each ``stat`` to ``calls``.

    A missing id raises ``FileNotFoundError``, as a real provider does. Every other operation
    is not part of the stored-id check and fails loudly.
    """

    def __init__(self, objects: dict[str, tuple[bytes, str | None]] | None = None) -> None:
        self.objects: dict[str, tuple[bytes, str | None]] = dict(objects or {})
        self.calls: list[tuple[str, str]] = []

    def put(self, path: str, data: bytes, content_type: str | None = None) -> None:
        self.objects[path] = (data, content_type)

    async def stat(self, path: str) -> ObjectStat:
        self.calls.append(("stat", path))
        if path not in self.objects:
            raise FileNotFoundError(path)
        data, content_type = self.objects[path]
        return ObjectStat(content_type=content_type, size=len(data))

    async def load(self, path: str) -> str:
        raise AssertionError(f"the stored-id check never loads: {path!r}")

    async def load_range(self, path: str, start: int, length: int) -> bytes:
        raise AssertionError(f"the stored-id check never loads: {path!r}")

    async def list(self, directory: str | None = None) -> list[str]:
        raise AssertionError(f"the stored-id check never lists: {directory!r}")

    async def upload(self, path: str, content: str) -> None:
        raise AssertionError(f"the stored-id check never writes: {path!r}")

    async def delete(self, path: str) -> None:
        raise AssertionError(f"the stored-id check never deletes: {path!r}")

    async def delete_dir(self, path: str) -> None:
        raise AssertionError(f"the stored-id check never deletes: {path!r}")
