"""A thread's stated language: the BCP 47 tag its run last stated the conversation is held in.

It never outlives the conversation: it is written with the thread's retention
(:func:`~tai42_skeleton.conversations.route_settings.thread_retention_ttl_seconds`), every record create that
refreshes the thread's mode extends it in the create's own atomic step, and the thread's delete removes it.
"""

from __future__ import annotations

from tai42_contract.locale import canonical_locale
from tai42_kit.clients.impl.redis import RedisClient

from tai42_skeleton.conversations import records as _records
from tai42_skeleton.conversations.record_store_base import RecordStoreBase, _text
from tai42_skeleton.conversations.route_settings import thread_retention_ttl_seconds
from tai42_skeleton.utils.redis_typing import awaited


class RecordLocaleMixin(RecordStoreBase):
    """The per-thread stated language."""

    async def get_thread_locale(self, thread_id: str) -> str | None:
        """The language last stated on ``thread_id``, ``None`` when none is."""
        async with _records.client_ctx(RedisClient, self.settings.redis) as r:
            stated = await awaited(r.get(self.settings.keyspace.thread_locale_key(thread_id)))
        return None if stated is None else _text(stated)

    async def set_thread_locale(self, thread_id: str, locale: str) -> str:
        """Keep ``locale`` as the language stated on ``thread_id``, in place of the last; its canonical spelling.

        A malformed tag raises :class:`~tai42_contract.locale.InvalidLocaleError` with nothing written.
        """
        stated = canonical_locale(locale)
        retention = await thread_retention_ttl_seconds(thread_id, self.settings)
        async with _records.client_ctx(RedisClient, self.settings.redis) as r:
            await awaited(
                r.set(
                    self.settings.keyspace.thread_locale_key(thread_id),
                    stated,
                    ex=retention,
                )
            )
        return stated

    async def delete_thread_locale(self, thread_id: str) -> None:
        """Remove the language stated on ``thread_id``; nothing where none is."""
        async with _records.client_ctx(RedisClient, self.settings.redis) as r:
            await awaited(r.delete(self.settings.keyspace.thread_locale_key(thread_id)))
