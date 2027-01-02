"""The lives one kind's roll sees on the census: which new ready ones stand for the workers it restarted.

A row names no predecessor, and a new worker claims the lowest free slot, so a replacement is not
recognised by its name. It is counted: every new ready life of the kind, less the ones that stand
for a worker the roll did not restart — one that came back, or restarted by itself, in whatever slot,
known by its old row being gone or decayed.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from tai42_skeleton.app.bus.models import WorkerKind, WorkerRow, WorkerState, presence_fresh


def row_named(rows: Sequence[WorkerRow], name: str) -> WorkerRow | None:
    """The census row of ``name``, ``None`` when it has none."""
    return next((row for row in rows if row.name == name), None)


def old_life_gone(rows: Sequence[WorkerRow], name: str, generation: int) -> bool:
    """Whether the life ``(name, generation)`` is gone from the census.

    True when its presence row is absent/expired, or a generation greater than
    the target's holds the name (a replacement took the slot).
    """
    row = row_named(rows, name)
    return row is None or row.generation > generation


class KindLives:
    """The lives of one kind as its roll knows them, and what the roll did to each.

    The known lives start as the pinned ones of the kind with the roll's first census over them
    (``name -> generation``), so a worker away at the start is known when it comes back. A new life
    is told from the pinned one of its name, or from the census's for a name not pinned.
    """

    def __init__(self, kind: WorkerKind, ttl: float, pinned: Mapping[str, int], census: Mapping[str, int]) -> None:
        """Start from the ``pinned`` lives of ``kind`` and its first ``census``, rows judged fresh against ``ttl``."""
        self._kind = kind
        self._ttl = ttl
        self._known = {**pinned, **census}
        self._began = {**census, **pinned}
        self._seen = set(census)
        self._restarted: set[str] = set()

    def visited(self, name: str, generation: int) -> None:
        """Record the life the roll found ready at ``name``: that worker itself, never a replacement."""
        self._known[name] = generation
        self._seen.add(name)

    def restarted(self, name: str) -> int:
        """Record that the roll restarted ``name``'s known life; returns how many workers it restarted so far."""
        self._restarted.add(name)
        return len(self._restarted)

    def new_ready(self, rows: Sequence[WorkerRow]) -> list[WorkerRow]:
        """The ready+fresh rows of the kind whose life is NEW vs the known ones.

        A name not known, or a generation greater than that name's known one. A
        ready-but-decayed row fails the freshness gate and is not counted as capacity,
        matching the ready+fresh discipline every other consumer applies.
        """
        return self._ready_since(rows, self._known)

    def new_since_start(self, rows: Sequence[WorkerRow]) -> list[WorkerRow]:
        """The ready+fresh rows of the kind whose life is NEW vs the pinned ones.

        A name not pinned is judged against the first census. A worker the roll found
        already restarted and left running is among them.
        """
        return self._ready_since(rows, self._began)

    def _ready_since(self, rows: Sequence[WorkerRow], lives: Mapping[str, int]) -> list[WorkerRow]:
        return [
            row
            for row in rows
            if row.kind is self._kind
            and row.state == WorkerState.ready
            and presence_fresh(row.pttl_ms, self._ttl)
            and (row.name not in lives or row.generation > lives[row.name])
        ]

    def replacements(self, rows: Sequence[WorkerRow]) -> int:
        """How many new ready lives stand for the workers the roll restarted.

        A worker the roll did not restart takes one new life off the count while its old life is
        gone or its row has decayed, as the life that follows it may have taken the slot of a
        restarted worker. One the roll never saw on the census takes one off only when its own slot
        holds a new life: it may stay away. The row of a worker that crashed stays fresh until its
        beats are overdue, and a census in that window reads as one where every worker is well: a
        successor that is ready within it is counted.
        """
        new = self.new_ready(rows)
        names = {row.name for row in new}
        others = sum(
            name in names or (name in self._seen and not self._beats(rows, name, generation))
            for name, generation in self._known.items()
            if name not in self._restarted
        )
        return max(0, len(new) - others)

    def _beats(self, rows: Sequence[WorkerRow], name: str, generation: int) -> bool:
        """Whether the life ``(name, generation)`` stands on the census with a fresh row."""
        row = row_named(rows, name)
        return row is not None and row.generation <= generation and presence_fresh(row.pttl_ms, self._ttl)
