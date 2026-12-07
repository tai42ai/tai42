"""A configuration's write stopped inside its span, raced by the lowering of a stored file it names.

:class:`Pause` stops a writer at one point until the test releases it. :func:`race_lowering`
starts the write, waits for it to reach the pause, starts the lowering, lets the loop run,
releases the write and answers whether the lowering was still waiting at the release, the write's
result and the lowering's outcome. :func:`lower_to_private` is the lowering: the share act's record
write making the file private. :func:`lowering_reads_the_configurations` lets the lowering's hold
read the configuration stores a test fakes.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass

import pytest
from tai42_kit.time_testing import WAIT_TIMEOUT_S

from tai42_skeleton.app import template_delete_referees
from tai42_skeleton.storage.ownership import StoredFileOwnership, stored_file_ownership
from tai42_skeleton.storage.stored_files import replace_stored_file_record

from .stored_settings import serve_stored_settings

#: Loop turns the lowering is given to land before the write is released.
_TURNS = 50


class Pause:
    """A point a writer awaits: it marks the point reached, then waits for :meth:`release`."""

    def __init__(self) -> None:
        self.reached = asyncio.Event()
        self._released = asyncio.Event()

    async def __call__(self) -> None:
        self.reached.set()
        await self._released.wait()

    def release(self) -> None:
        self._released.set()


@dataclass
class Race[T]:
    """What :func:`race_lowering` saw: the lowering waiting at the release, the write's result, its outcome."""

    lowering_waited: bool
    written: T
    lowered: BaseException | None


async def race_lowering[T](write: Awaitable[T], pause: Pause, lower: Callable[[], Awaitable[None]]) -> Race[T]:
    """Run ``write`` to ``pause``, start ``lower``, then release the write; the lowering's error is its outcome."""
    writing = asyncio.ensure_future(write)
    await asyncio.wait_for(pause.reached.wait(), WAIT_TIMEOUT_S)
    lowering = asyncio.ensure_future(lower())
    for _ in range(_TURNS):
        await asyncio.sleep(0)
    waited = not lowering.done()
    pause.release()
    try:
        written = await writing
    except BaseException:
        lowering.cancel()
        raise
    (lowered,) = await asyncio.gather(lowering, return_exceptions=True)
    return Race(lowering_waited=waited, written=written, lowered=lowered)


async def lower_to_private(resource_id: str) -> None:
    """Make ``resource_id`` private through the share act's record write, its record as it stands now."""
    as_read = await stored_file_ownership().get(resource_id)
    assert as_read is not None
    private = StoredFileOwnership.model_validate({**as_read.model_dump(), "visibility": "private", "shared_with": None})
    await replace_stored_file_record(resource_id, as_read, private, act="unshare")


@contextmanager
def lowering_reads_the_configurations(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """For the block, the policy and role referees read the stores a test fakes, an administrator acting.

    The settings referee reads the config service over an empty env store.
    """
    from .caller_reach import bound_caller

    serve_stored_settings(monkeypatch)
    monkeypatch.setattr(template_delete_referees, "_skeleton_store_configured", lambda: True)
    with bound_caller(monkeypatch, admin=True):
        yield


__all__ = ["Pause", "Race", "lower_to_private", "lowering_reads_the_configurations", "race_lowering"]
