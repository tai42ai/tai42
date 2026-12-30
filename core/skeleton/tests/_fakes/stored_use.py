"""The use check a template-layer test's own ``ResourceManager`` reads.

:class:`EveryStoredIdUsable` passes every stored id: the test exercises the template layer, not
the stored-file kind's reach, which the storage and template doors' tests prove over records.
"""

from __future__ import annotations

from collections.abc import Collection

from tai42_skeleton.template.stored_uses import TextHolder


class EveryStoredIdUsable:
    """Every stored id may be read as a source; nothing is read to say so."""

    def __init__(self, _holder: TextHolder | None = None) -> None:
        """Take no notice of whose the text is."""

    async def read(self, _resource_ids: Collection[str]) -> None:
        """Read nothing: no id needs a record."""

    async def check(self, _resource_id: str) -> None:
        """Pass ``_resource_id``."""

    async def check_held(self, _resource_id: str, _holder_id: str | None) -> None:
        """Pass ``_resource_id``, whoever's text names it."""
