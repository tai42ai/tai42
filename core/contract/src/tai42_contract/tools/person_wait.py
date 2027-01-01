"""Whether an attempt of a tool call waited for a person's answer.

The owner of a question says so with :func:`note_person_waited` as its wait begins, so the fact stands however the
question ends. Every attempt around the wait waited: that of the tool that asked, and that of each tool whose body
called it.

The mark is one object the attempt's context holds, so a task or a thread the attempt started, which works in a copy
of that context, marks the attempt itself. A root an attempt waits for, started in a context that inherits nothing, is
handed the attempt's mark (:func:`current_person_wait`) and stands under it (:func:`carried_person_wait`). A wait
another process waits for is written to the record both share by the mark of the attempt that owns the boundary, as it
is set (``on_waited``): the attempt does not wait before that has run, and where it fails the attempt fails there.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass


@dataclass(slots=True)
class PersonWait:
    """One attempt's mark: whether it waited, the mark of the attempt it was made in, and what its setting calls."""

    around: PersonWait | None
    on_waited: Callable[[], Awaitable[None]] | None = None
    waited: bool = False


_person_wait: ContextVar[PersonWait | None] = ContextVar("tai42_person_wait", default=None)


@contextmanager
def person_wait_scope(on_waited: Callable[[], Awaitable[None]] | None = None) -> Generator[PersonWait]:
    """One attempt: its mark, unset as it begins.

    ``on_waited`` is awaited once, as the mark is set, before the attempt waits; its failure is raised to the asker.
    """
    mark = PersonWait(around=_person_wait.get(), on_waited=on_waited)
    token = _person_wait.set(mark)
    try:
        yield mark
    finally:
        _person_wait.reset(token)


def current_person_wait() -> PersonWait | None:
    """The mark of the attempt in flight here, for a root it waits for to stand under; ``None`` outside one."""
    return _person_wait.get()


@contextmanager
def carried_person_wait(mark: PersonWait | None) -> Generator[None]:
    """Stand under ``mark``, the attempt that waits for this root: a wait inside the block marks it too."""
    token = _person_wait.set(mark)
    try:
        yield
    finally:
        _person_wait.reset(token)


async def note_person_waited() -> None:
    """Mark every attempt in flight around the caller as one that waited for a person's answer.

    It is awaited once the question was put to the person, before the wait for the answer: one refused before that
    waited for nobody. The failure of a mark's ``on_waited`` is raised, the mark set all the same.
    """
    mark = _person_wait.get()
    while mark is not None:
        if not mark.waited:
            mark.waited = True
            if mark.on_waited is not None:
                await mark.on_waited()
        mark = mark.around


__all__ = [
    "PersonWait",
    "carried_person_wait",
    "current_person_wait",
    "note_person_waited",
    "person_wait_scope",
]
