"""The per-thread conversation-mode store — keyspace 18 of the conversation bridge.

The ``thread_id`` → ``agent``/``manual`` override map, transient runtime state (NOT a
backup section) and Redis-backed.

An absent override means the thread's default stands. Only ``agent`` and ``manual`` are
storable values; anything else raises loudly, at the write and at the read, rather than being
coerced or silently ignored.

LIFETIME: the override never outlives the conversation. It is written with the thread's retention
(:func:`~tai42_skeleton.conversations.route_settings.thread_retention_ttl_seconds`: its route's, or for a linked
person's thread the longest among the routes the person spans), and every
new activity on the thread — each record create of an accept intake, an event, an operator
send or a completion — extends that window in the create's own atomic step
(:meth:`ConversationRecordStore.create_record`, an ``EXPIRE`` that NEVER recreates a missing
key, so absence stays the route default). A thread that goes quiet past the retention window loses
its override with its records, and a returning address starts at the route default again. An
explicit operator thread delete (:meth:`ConversationRecordStore.drop_thread`), or the delete of the last standing
route the thread is written in on (:meth:`ConversationRecordStore.drop_route_threads`), reclaims the key at once.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from tai42_contract.conversations import CONVERSATION_MODES, ConversationMode
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.redis import RedisClient

from tai42_skeleton.conversations.route_settings import thread_retention_ttl_seconds
from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.operations.errors import NotSupportedError
from tai42_skeleton.utils.redis_typing import awaited

if TYPE_CHECKING:
    from tai42_skeleton.conversations.managers.base_conversations_manager import BaseConversationsManager

_NO_BACKEND = "conversation thread mode requires the redis conversations backend"


def _validate_mode(mode: str) -> ConversationMode:
    """Return ``mode`` as a :data:`ConversationMode`, or raise on any other value.

    A mode is never coerced or defaulted.
    """
    if mode not in CONVERSATION_MODES:
        raise ValueError(f"conversation mode must be one of {list(CONVERSATION_MODES)}, got {mode!r}")
    return mode  # pyright: ignore[reportReturnType]


class ConversationModeStore:
    """The Redis-backed per-thread mode-override store (keyspace 18).

    Construction refuses with a loud 501 without the redis conversations backend.
    """

    def __init__(self, settings: ConversationsSettings, manager: BaseConversationsManager) -> None:
        """Store ``settings`` and the ``manager`` that builds the store.

        Refuse with a loud 501 without the redis conversations backend.
        """
        if settings.in_memory:
            raise NotSupportedError(_NO_BACKEND)
        self.settings = settings
        self.manager = manager

    async def get_mode(self, thread_id: str) -> ConversationMode | None:
        """The stored override for ``thread_id``, or ``None`` when none is set.

        A stored value that is not a known mode is corruption and raises.
        """
        async with client_ctx(RedisClient, self.settings.redis) as r:
            raw = await awaited(r.get(self.settings.keyspace.mode_key(thread_id)))
        if raw is None:
            return None
        value = raw.decode() if isinstance(raw, bytes) else raw
        return _validate_mode(value)

    async def set_mode(self, thread_id: str, mode: str) -> ConversationMode:
        """Set ``thread_id``'s override to ``mode`` (validated), returning the stored value.

        The override carries the thread's retention, so it never outlives the
        conversation; each record create on the thread extends it.
        """
        checked = _validate_mode(mode)
        retention = await thread_retention_ttl_seconds(self.manager, thread_id, self.settings)
        async with client_ctx(RedisClient, self.settings.redis) as r:
            await awaited(r.set(self.settings.keyspace.mode_key(thread_id), checked, ex=retention))
        return checked

    async def delete_mode(self, thread_id: str) -> bool:
        """Remove ``thread_id``'s override, returning whether one was removed."""
        async with client_ctx(RedisClient, self.settings.redis) as r:
            return bool(await awaited(r.delete(self.settings.keyspace.mode_key(thread_id))))


__all__ = ["ConversationModeStore"]
