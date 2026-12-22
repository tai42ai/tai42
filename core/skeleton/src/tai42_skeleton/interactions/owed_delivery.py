"""Whether the resume driven now left a run that waits for its end untold, so that its answer stays owed."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

__all__ = ["OwedDelivery", "noting_owed_delivery", "owe_delivery"]


@dataclass
class OwedDelivery:
    """Whether the drive it is bound around left a waiting run untold."""

    owed: bool = False


_owed_delivery: ContextVar[OwedDelivery | None] = ContextVar("tai42_interactions_owed_delivery", default=None)


@contextmanager
def noting_owed_delivery(note: OwedDelivery | None) -> Iterator[None]:
    """Note on ``note``, around a drive somebody waits for inline, whether it leaves a waiting run untold.

    ``None`` around a drive nobody does: one that leaves a run untold raises, and is driven again for it.
    """
    token = _owed_delivery.set(note)
    try:
        yield
    finally:
        _owed_delivery.reset(token)


def owe_delivery() -> None:
    """Note that the drive in force leaves a waiting run untold.

    Raises:
        RuntimeError: No drive that somebody waits for inline is in force.
    """
    note = _owed_delivery.get()
    if note is None:
        raise RuntimeError("no resume is driven here that somebody waits for inline: nothing keeps its answer owed")
    note.owed = True
