"""The built models each event loop keeps, dropped when the settings they were built under are reloaded.

A provider's client holds connections bound to the event loop that opened them, so a model built for one loop
serves that loop alone and is let go with it. A caller on no running loop has a set of its own, shared by all
such callers.
"""

import asyncio
import threading
from collections.abc import Callable
from functools import lru_cache
from weakref import WeakSet

from tai42_kit.llm._secret_kwargs import KwargsCacheKey
from tai42_kit.loop_bound import LoopRegistryMap, ResourceRegistry
from tai42_kit.settings import register_settings_reset

# The most built models one event loop keeps; the least recently used goes first.
_MODELS_KEPT = 64

type _Build[M] = Callable[[str, KwargsCacheKey], M]


class _Kept[M](ResourceRegistry):
    """The models one event loop, or the callers on none, keeps."""

    def __init__(self, build: _Build[M]) -> None:
        super().__init__()
        self._build = build
        self.drop()

    def drop(self) -> None:
        """Keep none of the models built so far, nor one whose build has begun."""
        self.model: _Build[M] = lru_cache(maxsize=_MODELS_KEPT)(self._build)

    async def close_all(self) -> None:
        """Drop the models with the loop; a caller that holds one keeps it."""
        await super().close_all()
        self.drop()


class ModelCache[M]:
    """``build``'s models by provider and settings, one set for each event loop."""

    def __init__(self, build: _Build[M]) -> None:
        """Keep what ``build`` returns."""
        self._build = build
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
        """The lookup of the running loop's models, or of the callers' on none; a worker thread may call it."""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return self._off_loop.model
        return self._by_loop.current().model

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
