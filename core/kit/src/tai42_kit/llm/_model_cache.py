"""The built models each event loop keeps, dropped when the settings they were built under are reloaded.

A provider's client holds connections bound to the event loop that opened them, so a model built for one loop
serves that loop alone and is let go with it. A caller on no running loop has a set of its own, shared by all
such callers. Its connections also open as the calls of one :data:`~tai42_kit.clients.connection_scope` open
theirs, so within a set a model serves the scope it was asked for under alone.
"""

import asyncio
import threading
from collections.abc import Callable, Hashable
from functools import lru_cache, partial
from weakref import WeakSet

from tai42_kit.clients import connection_scope
from tai42_kit.llm._secret_kwargs import KwargsCacheKey
from tai42_kit.loop_bound import LoopRegistryMap, ResourceRegistry
from tai42_kit.settings import register_settings_reset

# The most built models one event loop keeps; the least recently used goes first.
_MODELS_KEPT = 64

type _Build[M] = Callable[[str, KwargsCacheKey], M]
type _Lookup[M] = Callable[[Hashable | None, str, KwargsCacheKey], M]


class _Kept[M](ResourceRegistry):
    """The models one event loop, or the callers on none, keeps."""

    def __init__(self, build: _Build[M]) -> None:
        super().__init__()
        self._build = build
        self.drop()

    def drop(self) -> None:
        """Keep none of the models built so far, nor one whose build has begun."""
        build = self._build
        self.model: _Lookup[M] = lru_cache(maxsize=_MODELS_KEPT)(lambda _scope, provider, key: build(provider, key))

    async def close_all(self) -> None:
        """Drop the models with the loop; a caller that holds one keeps it."""
        await super().close_all()
        self.drop()


class ModelCache[M]:
    """``build``'s models by connection scope, provider and settings, one set for each event loop."""

    def __init__(self, build: _Build[M], *, connects: Callable[[str], bool] = lambda _provider: True) -> None:
        """Keep what ``build`` returns; a provider's model that never ``connects`` serves every scope."""
        self._build = build
        self._connects = connects
        self._lock = threading.Lock()
        self._every: WeakSet[_Kept[M]] = WeakSet()
        self._off_loop = self._kept()
        self._by_loop = LoopRegistryMap(self._kept, across_epochs=True)
        _CACHES.append(self)

    def _kept(self) -> _Kept[M]:
        kept = _Kept(self._build)
        with self._lock:
            self._every.add(kept)
        return kept

    def here(self) -> _Build[M]:
        """The lookup of the current scope's models on the running loop, or of the callers' on none.

        A worker thread may call it.
        """
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            kept = self._off_loop
        else:
            kept = self._by_loop.current()
        return partial(self._look_up, kept.model, connection_scope.get())

    def _look_up(self, model: _Lookup[M], scope: Hashable | None, provider: str, key: KwargsCacheKey) -> M:
        return model(scope if self._connects(provider) else None, provider, key)

    def cache_clear(self) -> None:
        """Drop every loop's models."""
        with self._lock:
            every = list(self._every)
        for kept in every:
            kept.drop()


_CACHES: list[ModelCache] = []


@register_settings_reset
def drop_built_models() -> None:
    """Drop every built model: its client holds the settings and the environment it was built under."""
    for cache in _CACHES:
        cache.cache_clear()
