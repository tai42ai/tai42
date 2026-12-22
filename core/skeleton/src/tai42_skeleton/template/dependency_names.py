"""The literal dependency names of each stored template a render parsed: a render names its closure before it loads."""

from __future__ import annotations

import math
import threading
from collections.abc import Callable, Iterable

from cachetools import LRUCache


class DependencyNames:
    """The names each parsed stored template includes, extends or imports by a literal name, bounded by ``max_size``.

    Past ``max_size`` (unbounded when ``None``; ``0`` keeps nothing) the least recently used is
    dropped. Every eviction of a stored template forgets its names. Locked: every loop of the
    process reads and writes it.
    """

    def __init__(self, *, max_size: int | None) -> None:
        """Start empty with the given bound."""
        self._names: LRUCache[str, frozenset[str]] = LRUCache(math.inf if max_size is None else max_size)
        self._lock = threading.Lock()

    def remember(self, template_id: str, names: frozenset[str]) -> None:
        """Keep ``names`` as the literal dependencies of the stored template ``template_id``."""
        with self._lock:
            if self._names.maxsize > 0:
                self._names[template_id] = names

    def closure(self, roots: Iterable[str]) -> frozenset[str]:
        """``roots`` and every name reached from them through the names kept; a name with none kept adds none."""
        reached = set(roots)
        frontier = list(reached)
        with self._lock:
            while frontier:
                for name in self._names.get(frontier.pop(), frozenset()):
                    if name not in reached:
                        reached.add(name)
                        frontier.append(name)
        return frozenset(reached)

    def forget(self, matches: Callable[[str], bool]) -> None:
        """Forget the names of every stored template whose id ``matches``."""
        with self._lock:
            for template_id in [kept for kept in self._names if matches(kept)]:
                del self._names[template_id]
