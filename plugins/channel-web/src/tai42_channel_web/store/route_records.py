"""One record per web route: how the store holds what a route sets whole, each kind under a key prefix of its own."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ValidationError
from tai42_kit.clients.impl.redis import scan_iter
from tai42_kit.clients.redis_text import redis_text

from tai42_channel_web.store.connection import _redis


@dataclass(frozen=True)
class RouteRecords[RecordT: BaseModel]:
    """The stored records of one kind, at most one for each web route's identity."""

    noun: str
    """What the kind is called in the text of ``error``."""
    prefix: str
    """What a record's key holds before the identity. It holds no glob metacharacter."""
    model: type[RecordT]
    payload: Callable[[RecordT], dict[str, Any]]
    """The record as it is stored."""
    error: type[Exception]
    """Raised for a stored record that does not parse as ``model``."""

    def _key(self, identity: str) -> str:
        return f"{self.prefix}{identity}"

    def _decode(self, identity: str, raw: str | bytes) -> RecordT:
        try:
            return self.model.model_validate_json(raw)
        except ValidationError as exc:
            raise self.error(
                f"the stored {self.noun} for web route {identity!r} are not valid {self.noun}: {exc}"
            ) from exc

    async def get(self, identity: str) -> RecordT | None:
        """The record stored for ``identity``, or ``None`` when none is set."""
        async with _redis() as redis:
            raw = await redis.get(self._key(identity))
        return None if raw is None else self._decode(identity, raw)

    async def set(self, identity: str, record: RecordT) -> None:
        """Store ``record`` as ``identity``'s whole record, replacing any already set."""
        async with _redis() as redis:
            await redis.set(self._key(identity), json.dumps(self.payload(record)))

    async def clear(self, identity: str) -> bool:
        """Delete ``identity``'s record; ``True`` when one was set."""
        async with _redis() as redis:
            return await redis.delete(self._key(identity)) > 0

    async def list(self) -> dict[str, RecordT]:
        """Every web route's stored record, keyed by identity.

        SCAN over the prefix; each key's identity is read back verbatim after it. A record deleted
        between the SCAN and the GET is skipped.
        """
        listed: dict[str, RecordT] = {}
        async with _redis() as redis:
            async for key in scan_iter(redis, f"{self.prefix}*"):
                key_str = redis_text(key)
                raw = await redis.get(key_str)
                if raw is None:
                    continue
                identity = key_str[len(self.prefix) :]
                listed[identity] = self._decode(identity, raw)
        return listed
