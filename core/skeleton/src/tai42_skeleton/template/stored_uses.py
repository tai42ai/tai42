"""The use check a resource manager asks of every stored id it reads as a source."""

from __future__ import annotations

from collections.abc import Callable, Collection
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


class ProviderFirstUses:
    """``uses``, asked only once the storage provider is there: with none registered no stored id exists to use.

    Each check, and each read of at least one id, calls ``require_provider`` first, which raises where
    no provider is registered, so no record answers before it.
    """

    def __init__(self, uses: StoredUses, require_provider: Callable[[], object]) -> None:
        """Ask ``uses`` once ``require_provider`` passes."""
        self._uses = uses
        self._require_provider = require_provider

    async def read(self, resource_ids: Collection[str], /) -> None:
        """Read through ``uses`` once the provider is there; no id reads nothing and needs none."""
        if resource_ids:
            self._require_provider()
        await self._uses.read(resource_ids)

    async def check(self, resource_id: str, /) -> None:
        """Check through ``uses`` once the provider is there."""
        self._require_provider()
        await self._uses.check(resource_id)
