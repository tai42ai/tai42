"""An exception and what stood behind it as it was raised."""

from __future__ import annotations

from collections.abc import Iterator


def raised_chain(exc: BaseException) -> Iterator[BaseException]:
    """``exc``, then each exception it was raised from or while handling, the nearest first and each once."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        yield current
        seen.add(id(current))
        current = current.__cause__ or current.__context__


__all__ = ["raised_chain"]
