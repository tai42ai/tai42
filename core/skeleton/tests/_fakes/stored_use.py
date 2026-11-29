"""The use check a template-layer test's own ``ResourceManager`` reads.

:class:`EveryStoredIdUsable` passes every stored id: the test exercises the template layer, not
the stored-file kind's reach, which the storage and template doors' tests prove over records.
"""

from __future__ import annotations

from collections.abc import Collection


class EveryStoredIdUsable:
    """Every stored id may be read as a source; nothing is read to say so."""

    async def read(self, _resource_ids: Collection[str]) -> None:
        """Read nothing: no id needs a record."""

    async def check(self, _resource_id: str) -> None:
        """Pass ``_resource_id``."""
