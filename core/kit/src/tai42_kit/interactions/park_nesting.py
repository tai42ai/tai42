"""In which chained calls a parked run is nested, read from the calls its step, and those above it, were made under."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from tai42_contract.interactions import reset_resumed_lineage, set_resumed_lineage

from tai42_kit.interactions.park_drivers import owner_of
from tai42_kit.interactions.park_index import ParkIndex

__all__ = ["nested_in_step", "nesting_of", "nesting_of_key"]


async def nesting_of(index: ParkIndex, thread_id: str, step: str) -> tuple[str, ...]:
    """The chain keys of the calls the run of the step is nested in, outermost first, through any driver's index.

    A step names the call its run was made under, and so does the step parked on that call, ended or not. A call no
    step holds, or whose caller went on without it, is the outermost one known; a step that is gone names none.
    """
    under = await _made_under(index, thread_id, step)
    nesting: list[str] = []
    while under is not None and under not in nesting:
        nesting.append(under)
        held = await _step_holding(under)
        under = None if held is None else await _made_under(*held)
    return tuple(reversed(nesting))


async def nesting_of_key(chain_key: str) -> tuple[str, ...]:
    """The nesting (:func:`nesting_of`) of the run parked on ``chain_key``; none where no step holds it."""
    held = await _step_holding(chain_key)
    return () if held is None else await nesting_of(*held)


async def _step_holding(chain_key: str) -> tuple[ParkIndex, str, str] | None:
    """The step parked on ``chain_key``, live or ended, ``None`` for none or where its run went on without the call."""
    owned = await owner_of(chain_key)
    if owned is None:
        return None
    index, entry = owned[0].index, owned[1]
    kind = index.tombstone_kind(entry)
    if kind == "detached":
        return None
    return index, *(index.entry_coordinates(entry) if kind == "live" else index.tombstone_coordinates(entry))


async def _made_under(index: ParkIndex, thread_id: str, step: str) -> str | None:
    """The call the run of a step was made under, read from the step or the record of its end; ``None`` for none."""
    barrier = await index.read_barrier(thread_id, step)
    named = await index.read_resolution(thread_id, step) if barrier is None else barrier
    return None if named is None else named.under


@asynccontextmanager
async def nested_in_step(index: ParkIndex, thread_id: str, step: str) -> AsyncIterator[None]:
    """Drive the step's run inside, nested where it is and under no chain routing, whatever surrounds the drive."""
    lineage = set_resumed_lineage(await nesting_of(index, thread_id, step))
    try:
        yield
    finally:
        reset_resumed_lineage(lineage)
