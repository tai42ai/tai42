"""What a parked run waits for behind a chain key: the step of another run, its deadline, the questions it is open on.

A key a run parks on for another run's end names no question. The step waited for lists the run as a waiter, and the
pointer written with it leads from the key to that step, in whichever registered driver's index it stands.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import NamedTuple

from tai42_kit.interactions.park_adoption import is_chained_park_key
from tai42_kit.interactions.park_drivers import owner_of, park_drivers
from tai42_kit.interactions.park_index import Barrier, ParkIndex

__all__ = ["OpenQuestions", "WaitedStep", "live_barrier", "open_questions_behind", "waited_deadline", "waited_step"]


@dataclass(frozen=True)
class WaitedStep:
    """The live step a waiter waits for: the index it stands in, its thread and its id."""

    index: ParkIndex
    thread_id: str
    step: str


class OpenQuestions(NamedTuple):
    """The questions a step still waits on, its own and those behind its chained calls, and their latest deadline.

    ``deadline`` is ``None`` where none of them has one. ``members`` names, per id, the member of the step it lies
    behind: itself for a question of the step's own, else the key of the chained call. ``handed`` are the ids the
    step's run passes to its caller: its own, and each of a run that every step on the way to it hands on; which of them
    are asked of the caller is the platform's to say.
    """

    ids: tuple[str, ...]
    deadline: datetime | None
    members: dict[str, str]
    handed: tuple[str, ...]


async def live_barrier(key: str) -> Barrier | None:
    """The barrier of the live step a run is parked on with ``key`` among its members, ``None`` where none stands."""
    owned = await owner_of(key)
    if owned is None or owned[0].index.tombstone_kind(owned[1]) != "live":
        return None
    driver, entry = owned
    return await driver.index.read_barrier(*driver.index.entry_coordinates(entry))


async def waited_step(key: str) -> WaitedStep | None:
    """The step the run parked on the chain key ``key`` waits for, ``None`` where no live step lists it."""
    for driver in park_drivers():
        if not driver.index.reachable:
            continue
        found = await driver.index.read_waited_step(key)
        if found is not None:
            return WaitedStep(driver.index, *found)
    return None


async def waited_deadline(key: str, given: datetime | None) -> datetime | None:
    """The deadline a park on ``key`` is to have: the latest of the step it waits for, ``given`` where none stands.

    ``None`` is no deadline. What the parking driver can hold a run to is its own bound to apply.
    """
    waited = await waited_step(key)
    barrier = None if waited is None else await waited.index.read_barrier(waited.thread_id, waited.step)
    return given if barrier is None else barrier.latest_deadline()


async def open_questions_behind(index: ParkIndex, thread_id: str, step: str) -> OpenQuestions:
    """Every open question the live step waits on, through each chained call it waits for, however deep, in any index.

    A chained call whose step ended, or has not parked, has none. A step that is gone has none. A step two calls wait
    for is reached through the one that hands it on, where one does.
    """
    ids: list[str] = []
    deadlines: list[datetime] = []
    seen: set[str] = set()
    members: dict[str, str] = {}
    handed: list[str] = []
    left: list[tuple[WaitedStep, str | None]] = []
    left_handed: list[tuple[WaitedStep, str | None]] = [(WaitedStep(index, thread_id, step), None)]
    while left_handed or left:
        hands = bool(left_handed)
        at, through = (left_handed or left).pop(0)
        barrier = await at.index.read_barrier(at.thread_id, at.step)
        if barrier is None:
            continue
        for member in barrier.open_members():
            if member in seen:
                continue
            seen.add(member)
            if is_chained_park_key(member):
                waited = await waited_step(member)
                if waited is not None:
                    onward = left_handed if hands and member in barrier.hands_on else left
                    onward.append((waited, through or member))
                continue
            ids.append(member)
            if hands:
                handed.append(member)
            members[member] = through or member
            deadline = barrier.deadlines.get(member)
            if deadline is not None:
                deadlines.append(deadline)
    return OpenQuestions(tuple(ids), max(deadlines, default=None), members, tuple(handed))
