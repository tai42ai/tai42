"""Tests for the call key, and for :class:`CacheStore`: the entry cap with LRU eviction,
expired-entry reclamation on write, monotonic-clock TTLs, the non-positive-cap guard, the
single-flight lock's life, and the env-configurable cap."""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import pytest
from pydantic import BaseModel, Field, Secret, SecretBytes, SecretStr
from tai42_contract.secrets import SecretValue
from tai42_kit.settings import reset_all_settings
from tai42_kit.utils.unset import UNSET

import tai42_toolbox._internal.extensions.cache_store as cache_store_module
from tai42_toolbox._internal.extensions.cache_store import (
    MISS,
    CacheSettings,
    CacheStore,
    Caller,
    cache_settings,
    call_key,
)

_NOBODY = Caller(user_id=None, thread=None, connection_id=None)


class _Model(BaseModel):
    shown: int = 1
    hidden: str = Field(default="", repr=False, exclude=True)


@dataclass
class _Record:
    shown: int
    hidden: str = field(default="", repr=False)


def _key(value: Any) -> Any:
    return call_key(_NOBODY, (), {"value": value})


class _Clock:
    """A controllable monotonic clock standing in for :func:`time.monotonic`."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def test_evicts_least_recently_used_at_cap() -> None:
    store = CacheStore(max_entries=2)
    store.write("a", 1, None)
    store.write("b", 2, None)
    # Touch "a" so "b" becomes the least-recently-used entry.
    assert store.read("a") == 1
    store.write("c", 3, None)

    assert store.read("b") is MISS
    assert store.read("a") == 1
    assert store.read("c") == 3


def test_write_reclaims_expired_entries_before_evicting(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = _Clock()
    monkeypatch.setattr(cache_store_module.time, "monotonic", clock)

    store = CacheStore(max_entries=2)
    store.write("a", 1, 10)  # expires at now + 10
    store.write("b", 2, None)
    clock.advance(20)  # "a" is now past its TTL

    # A third write reclaims the expired "a" rather than evicting the live "b".
    store.write("c", 3, None)

    assert store.read("a") is MISS
    assert store.read("b") == 2
    assert store.read("c") == 3


def test_write_reclaims_an_expired_non_lru_entry_and_keeps_the_live_lru(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = _Clock()
    monkeypatch.setattr(cache_store_module.time, "monotonic", clock)

    store = CacheStore(max_entries=2)
    store.write("a", 1, None)  # live, no TTL, and the least-recently-used entry
    store.write("b", 2, 10)  # expires at now + 10, and the more-recently-used entry
    clock.advance(20)  # "b" is now past its TTL, "a" is still live

    # At cap, the write reclaims the expired "b" regardless of LRU position, so the live LRU "a" survives.
    store.write("c", 3, None)

    assert store.read("a") == 1
    assert store.read("b") is MISS
    assert store.read("c") == 3


def test_write_overwrite_refreshes_recency_so_a_stale_key_is_evicted_first() -> None:
    store = CacheStore(max_entries=3)
    store.write("a", 1, None)
    store.write("b", 2, None)
    store.write("c", 3, None)
    # Overwriting "a" refreshes its recency, making it most-recently-used and "b"
    # the new least-recently-used entry.
    store.write("a", 10, None)
    store.write("d", 4, None)

    # The eviction dropped the new LRU "b", not the just-overwritten "a".
    assert store.read("b") is MISS
    assert store.read("a") == 10
    assert store.read("c") == 3
    assert store.read("d") == 4


def test_ttl_checked_against_monotonic_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = _Clock()
    monkeypatch.setattr(cache_store_module.time, "monotonic", clock)

    store = CacheStore(max_entries=8)
    store.write("k", "v", 5)

    clock.advance(4)
    assert store.read("k") == "v"  # still within the TTL window

    clock.advance(2)  # total 6 > 5
    assert store.read("k") is MISS


def test_non_positive_cap_raises() -> None:
    with pytest.raises(ValueError, match="must be positive"):
        CacheStore(max_entries=0)
    with pytest.raises(ValueError, match="must be positive"):
        CacheStore(max_entries=-1)


def test_eviction_skips_a_key_with_a_live_single_flight_lock() -> None:
    async def scenario() -> None:
        store = CacheStore(max_entries=2)
        store.write("a", 1, None)
        store.write("b", 2, None)
        # Hold a single-flight lock for "a": a concurrent caller is mid-flight on it.
        lock = store.key_lock("a")
        async with lock:
            # "a" is the least-recently-used entry, but its live lock protects it,
            # so the write evicts "b" instead.
            store.write("c", 3, None)
            assert store.read("a") == 1
            assert store.read("b") is MISS
            assert store.read("c") == 3

    asyncio.run(scenario())


def test_store_stays_over_cap_when_every_entry_is_locked() -> None:
    async def scenario() -> None:
        store = CacheStore(max_entries=1)
        # Two single-flight callers each hold their key's lock, so neither is evicted and the store exceeds its cap.
        async with store.key_lock("a"):
            store.write("a", 1, None)
            async with store.key_lock("b"):
                store.write("b", 2, None)
                assert store.read("a") == 1
                assert store.read("b") == 2

    asyncio.run(scenario())


def test_cap_is_env_configurable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CACHE_MAX_ENTRIES", "3")
    reset_all_settings()
    try:
        assert CacheSettings().max_entries == 3
        assert cache_settings().max_entries == 3
        # A default-constructed store adopts the env-configured cap.
        store = CacheStore()
        store.write("a", 1, None)
        store.write("b", 2, None)
        store.write("c", 3, None)
        store.write("d", 4, None)
        assert store.read("a") is MISS
        assert store.read("d") == 4
    finally:
        reset_all_settings()


@pytest.mark.parametrize(
    ("one", "other"),
    [
        (SecretStr("a"), SecretStr("b")),
        (SecretBytes(b"a"), SecretBytes(b"b")),
        (Secret({"token": "a"}), Secret({"token": "b"})),
        (SecretValue("a"), SecretValue("b")),
        ({"nested": [SecretStr("a")]}, {"nested": [SecretStr("b")]}),
        (_Model(hidden="a"), _Model(hidden="b")),
        (_Model(), _Model(shown=1)),
        (_Record(1, "a"), _Record(1, "b")),
        (1, True),
        (1, 1.0),
        (1, "1"),
        ({1: "a"}, {"1": "a"}),
        ([1], (1,)),
        (b"a", "b'a'"),
        (Decimal("1.0"), Decimal("1.00")),
        (datetime(2030, 1, 1, tzinfo=UTC), "2030-01-01 00:00:00+00:00"),
        (datetime(2030, 1, 1, tzinfo=UTC), datetime(2030, 1, 1, 1, tzinfo=timezone(timedelta(hours=1)))),
    ],
)
def test_differing_arguments_have_differing_keys(one: Any, other: Any) -> None:
    assert _key(one) != _key(other)


@pytest.mark.parametrize(
    ("one", "other"),
    [
        (SecretStr("a"), SecretStr("a")),
        (Secret({"token": "a"}), Secret({"token": "a"})),
        (SecretValue(["a"]), SecretValue(["a"])),
        (_Model(hidden="a"), _Model(hidden="a")),
        (_Record(1, "a"), _Record(1, "a")),
        ({"a": 1, "b": [2]}, {"b": [2], "a": 1}),
        ({1, 2}, {2, 1}),
        (UNSET, UNSET),
        (deque([1]), deque([1])),
        (bytearray(b"a"), bytearray(b"a")),
        (datetime(2030, 1, 1, tzinfo=UTC), datetime(2030, 1, 1, tzinfo=UTC)),
        (None, None),
    ],
)
def test_equal_arguments_have_equal_keys(one: Any, other: Any) -> None:
    assert _key(one) == _key(other)
    assert hash(_key(one)) == hash(_key(other))


def test_an_argument_no_key_can_describe_equals_no_other() -> None:
    class _Unhashable:
        __hash__ = None  # type: ignore[assignment]

    value = _Unhashable()
    assert _key(value) != _key(value)


def test_a_lock_lives_while_a_caller_holds_or_awaits_it() -> None:
    async def scenario() -> None:
        store = CacheStore(max_entries=1)
        lock = store.key_lock("a")
        assert store.key_lock("a") is lock
        store.write("a", 1, None)
        del lock

        # Nobody holds "a"'s lock any more, so its entry is evicted for the next one.
        store.write("b", 2, None)
        assert store.read("a") is MISS
        assert store.read("b") == 2

    asyncio.run(scenario())
