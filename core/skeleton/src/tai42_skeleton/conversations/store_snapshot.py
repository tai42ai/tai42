"""A per-process snapshot of an indexed Redis row store, tagged with the store's write token.

Each write script of such a store sets the store's version key to a fresh token in the same
atomic unit as its write, so a reader that holds a snapshot under the token it reads back holds
exactly the store's current rows. A token rather than a counter: after a flush the key is absent
and every later write mints a token no snapshot holds, so no snapshot can match a different
store state.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import MappingProxyType

from redis.asyncio import Redis
from tai42_kit.clients.redis_text import redis_text

from tai42_skeleton.conversations.redis_key_text import redis_key_text
from tai42_skeleton.utils.redis_typing import awaited


def new_write_token() -> str:
    """A fresh write token for one store write."""
    return uuid.uuid4().hex


@dataclass(frozen=True)
class StoreSnapshot[KeyT, ModelT]:
    """The rows of an indexed store as loaded under ``token``.

    ``unreadable`` holds the index members whose row was missing or unparseable at load; a
    single-row read of one of them reads the row live, as an uncached read would.
    """

    token: str | None
    rows: Mapping[KeyT, ModelT]
    unreadable: frozenset[str]


async def load_snapshot[KeyT, ModelT](
    client: Redis,
    held: StoreSnapshot[KeyT, ModelT] | None,
    *,
    version_key: str,
    index_key: str,
    row_key: Callable[[str], str],
    parse: Callable[[str, str], tuple[KeyT, ModelT]],
    member_noun: str,
    logger: logging.Logger,
) -> StoreSnapshot[KeyT, ModelT]:
    """The snapshot current for the store's write token: ``held``, or a new load when the token moved.

    The token is read FIRST: a write landing between it and the row reads leaves the new snapshot
    tagged with the older token, so the next read loads again. ``parse`` gives a member's row its key
    and model, and raises ``ValueError`` on a row it cannot read. A member with no row or an
    unreadable one is warned about on ``logger`` and left out of the rows.
    """
    token = await redis_key_text(client, version_key)
    if held is not None and held.token == token:
        return held
    members = sorted(redis_text(member) for member in await awaited(client.smembers(index_key)))
    raws = await awaited(client.mget([row_key(member) for member in members])) if members else []
    rows: dict[KeyT, ModelT] = {}
    unreadable: set[str] = set()
    for member, raw in zip(members, raws, strict=True):
        if raw is None:
            # Indexed member with no row: a corrupt state (the row key never expires).
            logger.warning("conversations: %s %r is indexed but has no row; skipping", member_noun, member)
            unreadable.add(member)
            continue
        try:
            key, row = parse(member, redis_text(raw))
        except ValueError:
            logger.warning("conversations: %s %r has an unparseable row and was skipped", member_noun, member)
            unreadable.add(member)
            continue
        rows[key] = row
    return StoreSnapshot(token=token, rows=MappingProxyType(rows), unreadable=frozenset(unreadable))
