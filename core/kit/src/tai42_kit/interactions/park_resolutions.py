"""What a park index keeps of the steps that ended: tombstones, resolution records and each thread's index of them."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Iterable, Mapping, Sequence
from datetime import datetime
from typing import Any, Final, Literal, cast

from tai42_kit.interactions._park_scripts import MARK_SERVED_SCRIPT, NOTE_RETURNED_SCRIPT
from tai42_kit.interactions._park_store import ParkStore
from tai42_kit.interactions._park_types import (
    ParkIndexCorruptError,
    ResolutionMissingError,
    ResolutionRecord,
    decode_value,
    decode_waiters,
    encode_value,
    validated_resolution,
)
from tai42_kit.interactions.park_lifetimes import barrier_ttl_seconds

# The marker field of a tombstone written in place of an entry. A resolved tombstone also carries
# the coordinates of its resolution record; a detached tombstone carries none.
RESOLVED_FIELD: Final[str] = "__park_resolved__"
TOMBSTONE_THREAD_FIELD: Final[str] = "thread_id"
TOMBSTONE_STEP_FIELD: Final[str] = "step"

# The field of a resolution record naming a waiter the end reached is this prefix and the waiter's chain key.
_SERVED_PREFIX: Final[str] = "served:"

TombstoneKind = Literal["live", "resolved", "detached"]


class ResolvedSteps(ParkStore):
    """The ends a park index keeps: who reads them, who marks them, who drops them."""

    @staticmethod
    def tombstone_kind(entry: Mapping[str, Any]) -> TombstoneKind:
        """Whether a read entry is a live entry, a resolved tombstone, or a detached tombstone."""
        if entry.get(RESOLVED_FIELD) is not True:
            return "live"
        if entry.get(TOMBSTONE_THREAD_FIELD) is None or entry.get(TOMBSTONE_STEP_FIELD) is None:
            return "detached"
        return "resolved"

    @staticmethod
    def tombstone_coordinates(entry: Mapping[str, Any]) -> tuple[str, str]:
        """The ``(thread_id, step)`` a resolved tombstone points at.

        Raises:
            ParkIndexCorruptError: ``entry`` is not a resolved tombstone.
        """
        if ResolvedSteps.tombstone_kind(entry) != "resolved":
            raise ParkIndexCorruptError("only a resolved tombstone carries resolution coordinates")
        return str(entry[TOMBSTONE_THREAD_FIELD]), str(entry[TOMBSTONE_STEP_FIELD])

    async def read_tombstone_resolution(self, entry: Mapping[str, Any]) -> ResolutionRecord | None:
        """The record a tombstone resolves to: the stored record of a resolved one, ``None`` for a detached one.

        Raises:
            ResolutionMissingError: A resolved tombstone's record is gone.
            ParkIndexCorruptError: ``entry`` is a live entry.
        """
        kind = self.tombstone_kind(entry)
        if kind == "detached":
            return None
        thread_id, step = self.tombstone_coordinates(entry)
        record = await self.read_resolution(thread_id, step)
        if record is None:
            raise ResolutionMissingError(thread_id, step)
        return record

    async def read_resolution(self, thread_id: str, step: str) -> ResolutionRecord | None:
        """A resolved step's record, or ``None`` when it has none."""
        from tai42_kit.clients.impl.redis import hgetall

        key = self.resolution_key(thread_id, step)
        async with self._client() as client:
            raw = await hgetall(client, key)
        if not raw:
            return None
        if "value" not in raw:
            raise ParkIndexCorruptError(f"resolution record {key!r} is malformed")
        return ResolutionRecord(
            thread_id=thread_id,
            step=step,
            resolution=validated_resolution(raw.get("resolution")),
            value=decode_value(json.loads(raw["value"])),
            waiters=decode_waiters(key, raw.get("waiters")),
            served=frozenset(name[len(_SERVED_PREFIX) :] for name in raw if name.startswith(_SERVED_PREFIX)),
            under=raw.get("under") or None,
            returned=(decode_value(json.loads(raw["returned"])),) if "returned" in raw else None,
            notes=decode_value(json.loads(raw["notes"])) if "notes" in raw else None,
        )

    async def mark_served(
        self, record: ResolutionRecord, chain_key: str, *, returned: tuple[Any] | None = None
    ) -> None:
        """Note on ``record``'s step that the waiter parked on ``chain_key`` is served.

        ``returned``: with the last of the step's waiters, what the platform delivers for the step, kept for a replay.

        Raises:
            ResolutionMissingError: The step's record is gone.
            ParkValueCodecError: ``returned`` cannot be stored.
        """
        kept = "" if returned is None else json.dumps(encode_value(returned[0]))
        async with self._client() as client:
            marked = await cast(
                "Awaitable[int]",
                client.eval(MARK_SERVED_SCRIPT, 1, self.resolution_key(record.thread_id, record.step), chain_key, kept),
            )
        if not marked:
            raise ResolutionMissingError(record.thread_id, record.step)

    async def note_returned(self, record: ResolutionRecord, returned: Any) -> None:
        """Note on ``record``'s step what the platform delivers for it, whoever of its waiters is still to be served.

        Raises:
            ResolutionMissingError: The step's record is gone.
            ParkValueCodecError: ``returned`` cannot be stored.
        """
        kept = json.dumps(encode_value(returned))
        async with self._client() as client:
            noted = await cast(
                "Awaitable[int]",
                client.eval(NOTE_RETURNED_SCRIPT, 1, self.resolution_key(record.thread_id, record.step), kept),
            )
        if not noted:
            raise ResolutionMissingError(record.thread_id, record.step)

    async def run_resolutions(self, thread_id: str) -> dict[str, list[str]]:
        """Every resolved step of a thread with its members, ``{}`` when none."""
        from tai42_kit.clients.impl.redis import hgetall

        async with self._client() as client:
            raw = await hgetall(client, self.run_resolutions_key(thread_id))
        return {step: json.loads(members) for step, members in raw.items()}

    async def drop_run_resolutions(self, thread_id: str, *, keep: str | None = None) -> None:
        """Drop every resolved step of a thread but ``keep`` (member tombstones and record), then its index.

        It reaches the ends of every run of the thread, so a consumer whose threads outlive their runs drops other
        runs' ends through it.
        """
        resolved = await self.run_resolutions(thread_id)
        async with self._client() as client, client.pipeline(transaction=True) as pipe:
            for step, members in resolved.items():
                if step == keep:
                    continue
                for member in members:
                    pipe.delete(self.entry_key(member))
                pipe.delete(self.resolution_key(thread_id, step))
            pipe.delete(self.run_resolutions_key(thread_id))
            await pipe.execute()

    async def drop_resolution(self, thread_id: str, step: str, *, member_ids: Iterable[str] = ()) -> list[str]:
        """Drop one resolved step: its record, its members' tombstones (and ``member_ids``), its index member.

        Returns the sorted member ids whose tombstones it dropped.
        """
        members = sorted(set((await self.run_resolutions(thread_id)).get(step, [])) | set(member_ids))
        async with self._client() as client, client.pipeline(transaction=True) as pipe:
            for member in members:
                pipe.delete(self.entry_key(member))
            pipe.delete(self.resolution_key(thread_id, step))
            pipe.hdel(self.run_resolutions_key(thread_id), step)
            await pipe.execute()
        return members

    async def detach(self, entry_ids: Sequence[str], *, expiry_ats: Iterable[datetime | None] = ()) -> None:
        """Tombstone keys that were claimed but never parked on, never overwriting an existing key.

        Each detached tombstone lives the held step's park-entry life — the entry floor, extended to
        outlast the LATEST of ``expiry_ats`` by the redelivery horizon (:func:`barrier_ttl_seconds`) — so a run
        whose chain was detached but which still fires the key until its own deadline finds the
        tombstone and its fire lands transparently, not a key the tombstone already dropped. A
        re-park grows it through :meth:`extend_horizon`. With no deadline the floor alone applies.
        """
        if not entry_ids:
            return
        ttl = barrier_ttl_seconds(expiry_ats)
        tombstone = json.dumps({RESOLVED_FIELD: True})
        async with self._client() as client, client.pipeline(transaction=True) as pipe:
            for entry_id in entry_ids:
                pipe.set(self.entry_key(entry_id), tombstone, ex=ttl, nx=True)
            await pipe.execute()
