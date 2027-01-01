"""A stack's worker lives as the bus census holds them: each worker slot's kind and generation."""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from tai42_e2e.stack import TaiStack
from tai42_e2e.variants import BusWorker


def lives_of(census: Iterable[BusWorker]) -> dict[str, tuple[str, int]]:
    """The lives of the census rows ``census``, ``{name: (kind, generation)}``."""
    return {worker.name: (worker.kind, worker.generation) for worker in census}


def census_lives(stack: TaiStack) -> dict[str, tuple[str, int]]:
    """The lives on ``stack``'s census now, ``{name: (kind, generation)}``."""
    return lives_of(stack.census())


def generations_of(lives: Mapping[str, tuple[str, int]], kind: str) -> dict[str, int]:
    """The generation of every life of ``kind`` in ``lives``, by slot name."""
    return {name: generation for name, (life_kind, generation) in lives.items() if life_kind == kind}


def worker_generations(stack: TaiStack, kind: str | None = None) -> dict[str, int]:
    """The generation of every worker on ``stack``'s census now, of ``kind`` when given, by slot name."""
    return {worker.name: worker.generation for worker in stack.census() if kind is None or worker.kind == kind}


__all__ = ["census_lives", "generations_of", "lives_of", "worker_generations"]
