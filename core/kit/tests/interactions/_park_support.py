"""A step parked by a test of the park index, and everything the store holds after it."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from tai42_kit.interactions.park_index import ParkIndex, ReplacedStep, StepFields

THREAD = "thread-1"


async def park(
    index: ParkIndex,
    step: str,
    entry_id: str,
    *,
    fields: dict[str, str] | None = None,
    replaces: ReplacedStep | None = None,
    other_steps: Sequence[StepFields] = (),
    entry_ttl: int = 1000,
    barrier_ttl: int = 2000,
) -> None:
    """Park a step of one entry."""
    await index.persist(
        thread_id=THREAD,
        step=step,
        entries={entry_id: {"asked": entry_id}},
        expected={entry_id: None},
        deadlines={entry_id: None},
        barrier_fields=fields,
        entry_ttl={entry_id: entry_ttl},
        barrier_ttl=barrier_ttl,
        replaces=replaces,
        other_steps=other_steps,
    )


async def stored(redis: Any) -> dict[str, Any]:
    """Every key the store holds, with its value and the moment it expires."""
    found: dict[str, Any] = {}
    for key in sorted(await redis.keys("*")):
        read = {"string": redis.get, "hash": redis.hgetall, "set": redis.smembers}[await redis.type(key)]
        found[key] = (await read(key), await redis.pexpiretime(key))
    return found
