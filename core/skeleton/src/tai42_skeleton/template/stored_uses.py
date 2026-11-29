"""The use check a resource manager asks of every stored id it reads as a source."""

from __future__ import annotations

from collections.abc import Collection
from typing import Protocol


class StoredUses(Protocol):
    """One reader's uses of stored ids, each checked on what one read fetched.

    :meth:`read` fetches what the check of the ids not read yet needs, in one round trip;
    :meth:`check` raises ``FileNotFoundError`` for an id the reader may not use, which then
    answers as one not stored, reading an id not read yet alone first.
    """

    async def read(self, resource_ids: Collection[str], /) -> None:
        """Fetch together what the check of those of ``resource_ids`` not read yet needs."""
        ...

    async def check(self, resource_id: str, /) -> None:
        """Assert the reader may use the stored id ``resource_id``."""
        ...
