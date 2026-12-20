"""How the faults of store reads run together in one ``asyncio.TaskGroup`` reach the caller."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from tai42_kit.settings import NotConfiguredError


@contextmanager
def faults_as_themselves() -> Iterator[None]:
    """Raise a task group's failure as itself where it is one fault; else its ``ExceptionGroup``.

    A lone failure is that fault. A provider whose setting is unset refuses every read the same
    way, so a group made only of :class:`~tai42_kit.settings.NotConfiguredError` is that one
    fault too. Failures of any other mix that landed together propagate as their group.
    """
    try:
        yield
    except ExceptionGroup as failed:
        if len(failed.exceptions) == 1 or all(isinstance(exc, NotConfiguredError) for exc in failed.exceptions):
            raise failed.exceptions[0] from None
        raise


__all__ = ["faults_as_themselves"]
