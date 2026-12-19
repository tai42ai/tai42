"""A bytes store whose deletes fail part-way through a set, as a provider's do when its disk goes mid-delete."""

from __future__ import annotations

from .memory_storage import InMemoryBytesStorage


class PartialDeleteStorage(InMemoryBytesStorage):
    """Deletes its first object, then fails every later delete."""

    def __init__(self, items: dict[str, bytes] | None = None) -> None:
        super().__init__(items)
        self.deleted = 0

    async def delete(self, path: str) -> None:
        if self.deleted:
            raise OSError("disk vanished mid-delete")
        self.deleted += 1
        await super().delete(path)
