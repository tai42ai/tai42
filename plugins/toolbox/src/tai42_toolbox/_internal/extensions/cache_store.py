"""Value store and call keys for the ``cache`` tool extension.

Each ``cache`` branch owns one :class:`CacheStore` — a per-key value store with
per-key single-flight locks — so branches never share cached results. The store
is separate from the makefun factory that presents the cached tool's signature.
"""

from __future__ import annotations

import asyncio
import time
from collections import deque
from collections.abc import Hashable, Iterable, Mapping, Sequence
from dataclasses import dataclass, fields, is_dataclass
from functools import singledispatch
from types import NoneType
from typing import Any
from weakref import WeakValueDictionary

from pydantic import BaseModel, Field, Secret
from pydantic_settings import SettingsConfigDict
from tai42_contract.secrets import SecretValue
from tai42_kit.settings import TaiBaseSettings, settings_cache

# A miss sentinel distinct from any real cached value, so ``None`` can be cached
# and read back without being mistaken for a miss.
MISS = object()


class CacheSettings(TaiBaseSettings):
    """Bound on the number of live entries a single cache branch retains."""

    model_config = SettingsConfigDict(env_prefix="CACHE_")

    max_entries: int = Field(
        default=1024,
        description=(
            "Most results each cache wrapper keeps; past it expired results go first, then the least recently used. "
            "Must be positive."
        ),
    )


@settings_cache
def cache_settings() -> CacheSettings:
    return CacheSettings()


@dataclass(frozen=True)
class Caller:
    """Whom a call acts for: the person, the thread of its state context, and the connection it is made with."""

    user_id: str | None
    thread: str | None
    connection_id: str | None


def call_key(caller: Caller, args: Sequence[Any], kwargs: Mapping[str, Any]) -> Hashable:
    """The key of a call: equal for equal arguments of one caller, and for no other two calls."""
    return caller, _argument_key(args), _argument_key(kwargs)


def _argument_key(value: Any) -> Hashable:
    """A hashable stand-in for ``value`` that differs wherever the value does, in what its text hides too."""
    # A plain text stands for itself: every other stand-in is a pair.
    return value if type(value) is str else (type(value), _content(value))


@singledispatch
def _content(value: Any) -> Hashable:
    """What tells ``value`` from another of its type.

    A value of a kind that is neither described here nor hashable equals no other, so its call is always a miss.
    """
    if is_dataclass(value) and not isinstance(value, type):
        return tuple(_argument_key(getattr(value, field.name)) for field in fields(value))
    if isinstance(value, Hashable):
        # Equal values may still be told apart by a tool: one instant in two time zones, 1.0 and 1.00.
        return value, repr(value)
    return object()


@_content.register(str)
@_content.register(bytes)
@_content.register(int)
@_content.register(NoneType)
def _same(value: Hashable) -> Hashable:
    return value


@_content.register(bytearray)
def _bytes(value: bytearray) -> Hashable:
    return bytes(value)


@_content.register(list)
@_content.register(tuple)
@_content.register(deque)
def _items(value: Iterable[Any]) -> Hashable:
    return tuple(map(_argument_key, value))


@_content.register(set)
@_content.register(frozenset)
def _members(value: Iterable[Any]) -> Hashable:
    return frozenset(map(_argument_key, value))


@_content.register(Mapping)
def _entries(value: Mapping[Any, Any]) -> Hashable:
    return frozenset((_argument_key(key), _argument_key(item)) for key, item in value.items())


@_content.register(BaseModel)
def _model_state(value: BaseModel) -> Hashable:
    return _argument_key(value.__getstate__())


@_content.register(SecretValue)
def _revealed(value: SecretValue) -> Hashable:
    return _argument_key(value.reveal())


@_content.register(Secret)
def _secret_content(value: Secret[Any]) -> Hashable:
    return _argument_key(value.get_secret_value())


class CacheStore:
    """One cache branch's value store with per-key single-flight locks.

    One lock per key so identical concurrent calls single-flight instead of stampeding
    the wrapped tool; a key's lock lives as long as a caller holds or awaits it. Holds at
    most ``max_entries`` live entries, evicting LRU after reclaiming expired ones, but never
    a key whose lock lives. TTLs use :func:`time.monotonic` so a wall-clock change
    never affects them.
    """

    def __init__(self, max_entries: int | None = None) -> None:
        cap = cache_settings().max_entries if max_entries is None else max_entries
        if cap <= 0:
            raise ValueError(f"CacheStore max_entries must be positive, got {cap}")
        self._max_entries = cap
        # Least recently used first. A plain dict: an ``OrderedDict`` hashes every key again as it is walked.
        self._values: dict[Hashable, tuple[Any, float | None]] = {}
        self._key_locks: WeakValueDictionary[Hashable, asyncio.Lock] = WeakValueDictionary()

    def read(self, key: Hashable) -> Any:
        """Return the live cached value for ``key``, or :data:`MISS` when absent or expired.

        Evicts an expired entry. A hit marks ``key`` most recently used for LRU
        ordering.
        """
        try:
            value, expire = entry = self._values.pop(key)
        except KeyError:
            return MISS
        if expire is None or time.monotonic() < expire:
            self._values[key] = entry
            return value
        return MISS

    def key_lock(self, key: Hashable) -> asyncio.Lock:
        """The single-flight lock for ``key``, one for every caller that keeps a reference to it."""
        return self._key_locks.setdefault(key, asyncio.Lock())

    def write(self, key: Hashable, value: Any, exp: float | None) -> None:
        """Store ``value`` under ``key`` with an ``exp``-seconds TTL, enforcing the entry cap.

        ``None`` or a non-positive ``exp`` stores it without expiry.
        """
        expire = time.monotonic() + exp if (exp is not None and exp > 0) else None
        # Reclaim expired entries before the cap check, so live ones aren't evicted first.
        self._drop_expired()
        self._values.pop(key, None)
        self._values[key] = (value, expire)
        self._evict_to_cap()

    def _drop_expired(self) -> None:
        """Remove every entry whose TTL has elapsed."""
        now = time.monotonic()
        expired = [key for key, (_, expire) in self._values.items() if expire is not None and expire <= now]
        for key in expired:
            del self._values[key]

    def _evict_to_cap(self) -> None:
        """Evict least-recently-used entries until within the cap.

        Keys whose single-flight lock lives are skipped; if every over-cap entry is
        locked the store stays temporarily above the cap rather than dropping an in-use value.
        """
        while len(self._values) > self._max_entries:
            victim = next((key for key in self._values if key not in self._key_locks), None)
            if victim is None:
                break
            del self._values[victim]
