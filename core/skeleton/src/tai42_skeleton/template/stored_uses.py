"""The use check a resource manager asks of every stored id it reads as a source, and whose a held source is."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Protocol

#: Reads the principal the names a record holds, itself or in its text, are used as: the record's owner.
#: A record that is gone raises :class:`~tai42_contract.ownership.HeldNameGoneError`.
type TextHolder = Callable[[], Awaitable[str]]


def held_by(owner: str) -> TextHolder:
    """The holder of the texts a record of ``owner``'s holds: each is read with ``owner``'s right."""

    async def holder() -> str:
        return owner

    return holder


# The stored ids a record holds in the work in flight, and the holder they are read for.
_HELD_SOURCES: ContextVar[tuple[frozenset[str], TextHolder] | None] = ContextVar("tai42_held_sources", default=None)


@contextmanager
def sources_held(resource_ids: Collection[str], holder: TextHolder) -> Iterator[None]:
    """Read each of ``resource_ids`` as a source with ``holder``'s right in the body; any other id is the reader's."""
    token = _HELD_SOURCES.set((frozenset(resource_ids), holder))
    try:
        yield
    finally:
        _HELD_SOURCES.reset(token)


def source_holder(resource_id: str) -> TextHolder | None:
    """The holder ``resource_id`` is read for as a source here, ``None`` where it is the reader's own."""
    held = _HELD_SOURCES.get()
    return held[1] if held is not None and resource_id in held[0] else None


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

    async def check_held(self, resource_id: str, holder_id: str | None, /) -> None:
        """Assert the owner of the stored text ``holder_id``, which names ``resource_id``, may use it.

        ``None`` is the text the reader renders itself, or the record that holds the source it reads:
        its owner is the principal its holder answers, and with no holder it is the reader's. Refuses
        as :meth:`check` does; an id no record stands under is
        :class:`~tai42_contract.ownership.HeldNameGoneError`. A text or a source that has no holder, or a
        text with no record yet, asks :meth:`check`.
        """
        ...


class StoredUsesOf(Protocol):
    """Starts one reader's uses: of a text or a source ``holder`` holds, or, with none, of one that is its own."""

    def __call__(self, holder: TextHolder | None = None, /) -> StoredUses:
        """The uses of one render or one read."""
        ...
