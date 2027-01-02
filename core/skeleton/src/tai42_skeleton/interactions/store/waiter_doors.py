"""The door of each run that waits on a chained call: the record the platform keeps of it under the call's chain key.

A run parked on a chain key has no question whose record would hold its door, so it has this one. The key is a member
of its run's park index and of its subjects', as a question's id is, so whoever reaches a run or a subject reaches it.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, cast

from redis.asyncio import Redis
from redis.exceptions import WatchError
from tai42_contract.interactions import RunDoor

from tai42_skeleton.utils.finite_json import readable_model_json

from . import records, serde
from .writes_base import _StoreWritesBase


class _StoreWaiterDoors(_StoreWritesBase):
    """The write, the growth, the read and the drop of a waiting run's door."""

    async def add_waiter_door(self, r: Redis, chain_key: str, door: RunDoor, ttl_seconds: int) -> None:
        """Keep ``door`` under ``chain_key`` for ``ttl_seconds``, in its run's and its subjects' indexes.

        A door standing there already is the one that stays, its life only lengthened. One MULTI under a WATCH of the
        record, so a merge, a drop or a lapse meanwhile is read again.

        A door the store cannot hold and read back raises
        :class:`~tai42_skeleton.utils.finite_json.UnstorableJsonError`: nothing is written then.
        """
        key = self.waiter_door_key(chain_key)
        async with r.pipeline() as pipe:
            while True:
                try:
                    await pipe.watch(key)
                    standing = await self._stored_door(pipe, chain_key)
                    pipe.multi()
                    if standing is None:
                        stored = readable_model_json(door, f"the door of the run that waits on {chain_key!r}")
                        pipe.hset(key, "door", stored)
                    self._queue_waiter_door_life(pipe, chain_key, standing or door, ttl_seconds)
                    await pipe.execute()
                except WatchError:
                    continue
                return

    async def extend_waiter_door(self, r: Redis, chain_key: str, ttl_seconds: int) -> None:
        """Lengthen the life of the door under ``chain_key`` to ``ttl_seconds``, never shorter; a no-op for none."""
        await self._change_waiter_door(
            r, chain_key, lambda pipe, door: self._queue_waiter_door_life(pipe, chain_key, door, ttl_seconds)
        )

    async def read_waiter_door(self, r: Redis, chain_key: str) -> RunDoor | None:
        """The door of the run that waits under ``chain_key``, ``None`` where none is held."""
        return await self._stored_door(r, chain_key)

    async def drop_waiter_door(self, r: Redis, chain_key: str) -> None:
        """Drop the door under ``chain_key`` and its place in every index; a no-op for none."""

        def drop(pipe: Any, door: RunDoor) -> None:
            self._queue_waiter_door_drop(pipe, chain_key, door)
            self._queue_run_leave(pipe, door.run_delivery_id, chain_key)

        await self._change_waiter_door(r, chain_key, drop)

    async def _change_waiter_door(self, r: Redis, chain_key: str, queue: Callable[[Any, RunDoor], None]) -> None:
        """Run what ``queue`` enqueues for the door under ``chain_key`` in one MULTI; a no-op where none is held.

        The MULTI is under a WATCH of the record, so a door changed meanwhile is read again.
        """
        key = self.waiter_door_key(chain_key)
        async with r.pipeline() as pipe:
            while True:
                try:
                    await pipe.watch(key)
                    door = await self._stored_door(pipe, chain_key)
                    if door is None:
                        await pipe.reset()
                        return
                    pipe.multi()
                    queue(pipe, door)
                    await pipe.execute()
                except WatchError:
                    continue
                return

    async def _stored_door(self, reader: Any, chain_key: str) -> RunDoor | None:
        """The door ``reader``, a client or a watching pipeline, reads under ``chain_key``."""
        raw = await cast("Awaitable[str | bytes | None]", reader.hget(self.waiter_door_key(chain_key), "door"))
        return None if raw is None else RunDoor.model_validate_json(serde.as_str(raw))

    def _queue_waiter_door_drop(self, pipe: Any, chain_key: str, door: RunDoor | None) -> None:
        """Enqueue the drop of ``door``, that under ``chain_key``, and of its place in its subjects' indexes.

        Nothing where no door is held.
        """
        if door is None:
            return
        pipe.delete(self.waiter_door_key(chain_key))
        for target_kind, target_name, kind, subject in _subject_keys(door):
            pipe.srem(self.subject_parks_key(target_kind, target_name, kind, subject), chain_key)

    def _queue_waiter_door_life(self, pipe: Any, chain_key: str, door: RunDoor, ttl_seconds: int) -> None:
        """Enqueue ``chain_key``'s membership in the indexes of ``door``, all of it to live ``ttl_seconds`` at least."""
        lives = [self.waiter_door_key(chain_key)]
        run_parks_key = self.run_parks_key(door.run_delivery_id)
        pipe.sadd(run_parks_key, chain_key)
        lives.append(run_parks_key)
        for target_kind, target_name, kind, subject in _subject_keys(door):
            parks_key = self.subject_parks_key(target_kind, target_name, kind, subject)
            scopes_key = self.subject_scopes_key(kind, subject)
            pipe.sadd(parks_key, chain_key)
            pipe.sadd(scopes_key, f"{target_kind}:{target_name}")
            lives += [parks_key, scopes_key]
        for life in lives:
            pipe.expire(life, ttl_seconds, nx=True)
            pipe.expire(life, ttl_seconds, gt=True)


def _subject_keys(door: RunDoor) -> list[tuple[Any, str, str, str]]:
    """The subjects the run of ``door`` is about, as the index keys name them."""
    about = None if door.state_context is None else door.state_context.addressed_subjects()
    return [] if about is None else records.iter_subject_keys(records.subjects_descriptor(about))
