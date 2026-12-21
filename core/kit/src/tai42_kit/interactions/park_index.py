"""The durable park index a driver keeps for the runs it parks on an async ``ask``.

When a driver parks a run, the platform keeps only the interaction id; the driver reverses it
to its own run through this index. One consumer namespace holds, on one Redis:

* an ENTRY per resume key (an interaction id, or any key the consumer resumes by), carrying the
  consumer's own opaque rebuild payload;
* a BARRIER per parked step (a thread's set of asks resolved together): the consumer's
  opaque ``expected`` map, keyed by member id, the deadline each of the step's entry ids stands
  to, the answers buffered so far, and any opaque consumer fields;
* a DRIVE LEASE per step, so exactly one worker drives a completed barrier, with a
  heartbeat and a token-checked release;
* a RESOLUTION RECORD per resolved step and a TOMBSTONE in place of every member entry,
  so a lapped redelivery replays what the first drive returned;
* a RUN-RESOLUTION INDEX per thread (every resolved step and its members), so a kill can
  reach every stored outcome of a run;
* a POINTER per waiter of a live step, from the key the waiter parks on to the step that lists it,
  so whoever holds the key alone finds the step waited for;
* a LIVE SET per thread (its steps whose barrier is live), so a checkpoint sweep can tell
  a parked thread from an abandoned one.

The module imports no Redis client at import time: the client is reached lazily, so a consumer
whose import graph excludes Redis may import this module. Every Redis error propagates.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable, Collection, Iterable, Mapping, Sequence
from datetime import datetime
from typing import Any, Final, cast

from tai42_contract.interactions import chained_lineage

from tai42_kit.interactions._park_scripts import (
    ADD_WAITER_SCRIPT,
    BUFFER_SCRIPT,
    EXTEND_HORIZON_SCRIPT,
    EXTEND_STEP_SCRIPT,
    EXTEND_TOMBSTONE_SCRIPT,
    FINALIZE_SCRIPT,
    MEMBER_ANSWERED,
    PERSIST_SCRIPT,
    REMOVE_WAITER_SCRIPT,
    REPLACE_SCRIPT,
    SET_BARRIER_FIELDS_SCRIPT,
    STEP_END_FIELDS_UNREAD,
    STEP_END_LEASE_LOST,
)
from tai42_kit.interactions._park_types import (
    Barrier,
    BarrierFieldsUnreadError,
    BarrierNotFoundError,
    BufferResult,
    DriveInProgressError,
    FieldsRead,
    LeaseLostError,
    MemberAnsweredError,
    ParkIndexCorruptError,
    ParkIndexError,
    ParkValueCodecError,
    ReplacedStep,
    Resolution,
    ResolutionMissingError,
    ResolutionRecord,
    StepAlreadyResolvedError,
    StepFields,
    WaitCycleError,
    Waiter,
    decode_deadlines,
    decode_value,
    decode_waiters,
    encode_deadline,
    encode_deadlines,
    encode_value,
    validated_resolution,
)
from tai42_kit.interactions.park_lease import DRIVE_LEASE_HEARTBEAT_SECONDS, DRIVE_LEASE_SECONDS, DriveLease
from tai42_kit.interactions.park_lifetimes import (
    ENTRY_TTL_FLOOR_SECONDS,
    barrier_ttl_seconds,
    entry_ttl_seconds,
    resolution_ttl_seconds,
)
from tai42_kit.interactions.park_resolutions import (
    RESOLVED_FIELD,
    TOMBSTONE_STEP_FIELD,
    TOMBSTONE_THREAD_FIELD,
    ResolvedSteps,
    TombstoneKind,
)

__all__ = [
    "DRIVE_LEASE_HEARTBEAT_SECONDS",
    "DRIVE_LEASE_SECONDS",
    "ENTRY_TTL_FLOOR_SECONDS",
    "RESOLVED_FIELD",
    "Barrier",
    "BarrierFieldsUnreadError",
    "BarrierNotFoundError",
    "BufferResult",
    "DriveInProgressError",
    "DriveLease",
    "FieldsRead",
    "LeaseLostError",
    "MemberAnsweredError",
    "ParkIndex",
    "ParkIndexCorruptError",
    "ParkIndexError",
    "ParkValueCodecError",
    "ReplacedStep",
    "Resolution",
    "ResolutionMissingError",
    "ResolutionRecord",
    "StepAlreadyResolvedError",
    "StepFields",
    "TombstoneKind",
    "WaitCycleError",
    "Waiter",
    "barrier_ttl_seconds",
    "decode_value",
    "encode_value",
    "entry_ttl_seconds",
    "resolution_ttl_seconds",
    "step_id",
]

# Every live entry the index writes carries its ``[thread_id, step]`` under this field, so the
# index locates an entry's barrier from the entry alone; the rest of the entry is the consumer's.
_ENTRY_COORDINATES_FIELD: Final[str] = "__park_step__"

_EXPECTED_FIELD: Final[str] = "expected"
_DEADLINES_FIELD: Final[str] = "deadlines"
_WAITERS_FIELD: Final[str] = "waiters"
_UNDER_FIELD: Final[str] = "under"
_HANDS_ON_FIELD: Final[str] = "hands_on"
_INDEX_FIELDS: Final[frozenset[str]] = frozenset(
    {_EXPECTED_FIELD, _DEADLINES_FIELD, _WAITERS_FIELD, _UNDER_FIELD, _HANDS_ON_FIELD, "served", "returned"}
)
_OUTPUT_PREFIX: Final[str] = "output:"


def step_id(member_ids: Iterable[str]) -> str:
    """A deterministic step id: a sha256 over the sorted member ids, insensitive to their order."""
    return hashlib.sha256(",".join(sorted(member_ids)).encode("utf-8")).hexdigest()


def _stored_deadlines(barrier_key: str, encoded: str | None) -> dict[str, datetime | None]:
    """The deadlines a live barrier stores; one without them is corrupt."""
    if encoded is None:
        raise ParkIndexCorruptError(f"park barrier {barrier_key!r} has no deadlines")
    return decode_deadlines(encoded)


def _is_index_field(name: str) -> bool:
    """Whether a barrier field is one the index writes itself."""
    return name in _INDEX_FIELDS or name.startswith(_OUTPUT_PREFIX)


def _refuse_reserved_fields(names: Collection[str]) -> None:
    """Raise for a consumer's barrier field the index writes itself, or that has no name."""
    reserved = [name for name in names if _is_index_field(name)]
    if reserved:
        raise ValueError(f"barrier fields {reserved} are owned by the park index")
    if "" in names:
        raise ValueError("a barrier field needs a name")


def _refuse_index_prefix(prefix: str) -> None:
    """Raise for a prefix that a barrier field the index writes itself can start with; the empty one names no field."""
    if prefix == "":
        return
    if _is_index_field(prefix) or any(owned.startswith(prefix) for owned in (*_INDEX_FIELDS, _OUTPUT_PREFIX)):
        raise ValueError(f"the prefix {prefix!r} matches barrier fields owned by the park index")


def _encoded_hands_on(hands_on: Collection[str], expected: Mapping[str, Any]) -> str:
    """The members whose questions a step hands on, as its barrier stores them; one it does not wait on is refused."""
    if unknown := sorted(set(hands_on) - expected.keys()):
        raise ValueError(f"the park hands on {unknown}, which it does not wait on")
    return json.dumps(sorted(hands_on))


def _step_pointer(thread_id: str, step: str) -> str:
    """A step as a waiter's pointer names it."""
    return json.dumps([thread_id, step])


def _nested_in(members: Sequence[str], *, but: str | None = None) -> list[int]:
    """The positions of the members the current context is nested in, ``but`` left out."""
    around = chained_lineage()
    return [at for at, member in enumerate(members) if member != but and member in around]


def _refuse_gone_step(outcome: int, other_steps: Sequence[StepFields]) -> None:
    """Raise where a park's script wrote nothing since a step the park depends on is gone."""
    if outcome < 0:
        gone = other_steps[-outcome - 1]
        raise BarrierNotFoundError(gone.thread_id, gone.step)


class ParkIndex(ResolvedSteps):
    """One consumer's park index under its own key namespace on its own Redis."""

    async def persist(
        self,
        *,
        thread_id: str,
        step: str,
        entries: Mapping[str, Mapping[str, Any]],
        expected: Mapping[str, Any],
        deadlines: Mapping[str, datetime | None],
        barrier_fields: Mapping[str, str] | None = None,
        entry_ttl: Mapping[str, int],
        barrier_ttl: int,
        replaces: ReplacedStep | None = None,
        other_steps: Sequence[StepFields] = (),
        waiter: Waiter | None = None,
        under: str | None = None,
        hands_on: Collection[str] = (),
    ) -> None:
        """Write a parked step's entries, its barrier and its live-set membership, all or nothing.

        Each entry is written whole under its own TTL; the barrier holds ``expected`` (keyed by
        member id), ``deadlines`` and ``barrier_fields``; the thread's live set lasts as long as its
        longest-lived barrier. ``deadlines`` is the deadline of every entry id the step waits on, an id
        whose entry another step holds among them, ``None`` for one that has none.

        ``replaces``: the step the run leaves for this one, which may have this one's own id. It ends
        ``suspended``, as :meth:`finalize` ends a step, in the same write and before this one is written; its
        lease is consumed.

        ``other_steps``: consumer fields this write puts onto the barriers of steps it neither parks nor ends. A
        barrier that is gone is never created: it refuses the park where the park depends on it, else it is skipped.
        The park's barrier and live set are given at least the life every barrier it depends on has left at this
        write, whatever ``barrier_ttl`` is. Where one of those grows later, the park grows by :meth:`extend_step` alone.
        An entry another step's ``deadline_for`` names takes that step's deadline as the park is written.

        ``waiter``: the run that waits for the step's end, added to its waiters unless one of its chain key is there.
        A step parked again keeps its waiters, and so does one that ``replaces`` another, which takes that one's. Each
        waiter's pointer names this step, and lasts as long as its barrier.

        ``under``: the chain key the step's run was dispatched under, ``None`` for the outermost run of its tree. A step
        parked again, or one that ``replaces`` another, keeps the one the first park gave.

        ``hands_on``: the members, each the chain key of a call the step waits for, whose questions the step's run
        passes to its caller; each park gives its own.

        Raises:
            ValueError: An entry is given no deadline, the TTL of an entry or of the barrier is under one second,
                ``barrier_fields`` or ``other_steps`` names a field the index owns or one with no name,
                ``other_steps`` names the step parked or replaced, or ``replaces`` a lease or a prefix
                :meth:`finalize` refuses, a ``deadline_for`` names no entry of the park, or ``hands_on`` a member
                the step does not wait on.
            LeaseLostError: The lease of ``replaces`` no longer holds its step.
            BarrierFieldsUnreadError: The replaced step's barrier holds a field ``replaces`` did not read.
            BarrierNotFoundError: A step the park depends on is gone; nothing is written, and the lease of
                ``replaces`` still holds its step.
            ParkValueCodecError: The value of ``replaces`` cannot be stored.
        """
        if undated := sorted(entries.keys() - deadlines.keys()):
            raise ValueError(f"no deadline given for {undated}")
        if lapsed := sorted(entry_id for entry_id in entries if entry_ttl[entry_id] < 1):
            raise ValueError(f"the TTL given for {lapsed} is under one second")
        if barrier_ttl < 1:
            raise ValueError(f"the barrier TTL {barrier_ttl} is under one second")
        consumer_fields = dict(barrier_fields or {})
        _refuse_reserved_fields(consumer_fields)
        own_steps = {(thread_id, step)}
        if replaces is not None:
            own_steps.add((replaces.lease.thread_id, replaces.lease.step))
        entry_ids = list(entries)
        for other in other_steps:
            _refuse_reserved_fields(other.fields)
            if (other.thread_id, other.step) in own_steps:
                raise ValueError(f"step {other.step!r} is one the park writes itself, not another step")
            if other.deadline_for is not None and other.deadline_for not in entries:
                raise ValueError(f"{other.deadline_for!r} waits for step {other.step!r} but is no entry of the park")
        fields = {
            _EXPECTED_FIELD: json.dumps(dict(expected)),
            _HANDS_ON_FIELD: _encoded_hands_on(hands_on, expected),
            **consumer_fields,
        }
        keys = [
            self.barrier_key(thread_id, step),
            self.live_set_key(thread_id),
            *(self.entry_key(entry_id) for entry_id in entries),
            *(self.barrier_key(other.thread_id, other.step) for other in other_steps),
        ]
        args = [
            step,
            str(barrier_ttl),
            "" if waiter is None else waiter.chain_key,
            "" if waiter is None else waiter.encoded(),
            encode_deadlines(deadlines),
            under or "",
            self.waited_by_prefix,
            _step_pointer(thread_id, step),
        ]
        for entry_id, entry in entries.items():
            stored = {**dict(entry), _ENTRY_COORDINATES_FIELD: [thread_id, step]}
            args += [json.dumps(stored), str(entry_ttl[entry_id])]
        args += [part for pair in fields.items() for part in pair]
        args.append(
            json.dumps(
                [
                    {
                        "must_stand": other.must_stand,
                        "fields": [part for pair in other.fields.items() for part in pair],
                        "deadline_for": other.deadline_for or "",
                        "entry": 0 if other.deadline_for is None else entry_ids.index(other.deadline_for) + 1,
                        "at_most": "" if other.at_most is None else encode_deadline(other.at_most),
                    }
                    for other in other_steps
                ]
            )
        )
        if replaces is None:
            async with self._client() as client:
                outcome = await cast("Awaitable[int]", client.eval(PERSIST_SCRIPT, len(keys), *keys, *args))
            _refuse_gone_step(outcome, other_steps)
            return
        end_keys, end_args = self._step_end(
            replaces.lease,
            member_ids=replaces.member_ids,
            resolution="suspended",
            value=replaces.value,
            fields_read=replaces.fields_read,
        )
        await self._end_step(replaces.lease, REPLACE_SCRIPT, [*end_keys, *keys], [*end_args, *args], other_steps)

    async def threads_with_live_barriers(self, thread_ids: Sequence[str]) -> set[str]:
        """The subset of ``thread_ids`` with at least one live barrier."""
        if not thread_ids:
            return set()
        async with self._client() as client:
            async with client.pipeline(transaction=False) as pipe:
                for thread_id in thread_ids:
                    pipe.smembers(self.live_set_key(thread_id))
                members: list[set[str]] = await pipe.execute()
            probes = [
                (thread_id, step)
                for thread_id, steps in zip(thread_ids, members, strict=True)
                for step in sorted(steps)
            ]
            if not probes:
                return set()
            async with client.pipeline(transaction=False) as pipe:
                for thread_id, step in probes:
                    pipe.exists(self.barrier_key(thread_id, step))
                exists: list[int] = await pipe.execute()
        return {thread_id for (thread_id, _step), found in zip(probes, exists, strict=True) if found}

    async def live_steps(self, thread_id: str) -> list[str]:
        """The steps of ``thread_id``'s live set whose barrier still stands, sorted."""
        async with self._client() as client:
            steps = sorted(await cast("Awaitable[set[str]]", client.smembers(self.live_set_key(thread_id))))
            if not steps:
                return []
            async with client.pipeline(transaction=False) as pipe:
                for step in steps:
                    pipe.exists(self.barrier_key(thread_id, step))
                exists: list[int] = await pipe.execute()
        return [step for step, found in zip(steps, exists, strict=True) if found]

    async def read_entry(self, entry_id: str) -> dict[str, Any] | None:
        """The entry or tombstone stored for ``entry_id``, or ``None`` when there is none."""
        async with self._client() as client:
            raw = await client.get(self.entry_key(entry_id))
        if raw is None:
            return None
        entry = json.loads(raw)
        if not isinstance(entry, dict):
            raise ParkIndexCorruptError(f"park entry {self.entry_key(entry_id)!r} is not a JSON object")
        return entry

    async def read_barrier(self, thread_id: str, step: str) -> Barrier | None:
        """A step's barrier, or ``None`` when it is gone; buffered answers are decoded."""
        from tai42_kit.clients.impl.redis import hgetall

        key = self.barrier_key(thread_id, step)
        async with self._client() as client:
            raw = await hgetall(client, key)
        if not raw:
            return None
        if _EXPECTED_FIELD not in raw:
            raise ParkIndexCorruptError(f"park barrier {key!r} has no expected map")
        outputs = {
            field[len(_OUTPUT_PREFIX) :]: decode_value(json.loads(value))
            for field, value in raw.items()
            if field.startswith(_OUTPUT_PREFIX)
        }
        fields = {field: value for field, value in raw.items() if not _is_index_field(field)}
        return Barrier(
            expected=json.loads(raw[_EXPECTED_FIELD]),
            deadlines=_stored_deadlines(key, raw.get(_DEADLINES_FIELD)),
            outputs=outputs,
            fields=fields,
            waiters=decode_waiters(key, raw.get(_WAITERS_FIELD)),
            under=raw.get(_UNDER_FIELD) or None,
            hands_on=frozenset(json.loads(raw.get(_HANDS_ON_FIELD) or "[]")),
        )

    async def read_waited_step(self, chain_key: str) -> tuple[str, str] | None:
        """The ``(thread_id, step)`` the waiter parked on ``chain_key`` waits for, ``None`` where no step lists it."""
        async with self._client() as client:
            raw = await client.get(self.waited_by_key(chain_key))
        if raw is None:
            return None
        thread_id, step = json.loads(raw)
        return thread_id, step

    async def set_barrier_fields(self, thread_id: str, step: str, fields: Mapping[str, str]) -> bool:
        """Write consumer fields onto a live barrier; ``False`` (nothing written) when the barrier is gone."""
        if not fields:
            raise ValueError("set_barrier_fields needs at least one field")
        _refuse_reserved_fields(fields)
        args = [part for pair in fields.items() for part in pair]
        async with self._client() as client:
            written = await cast(
                "Awaitable[int]",
                client.eval(SET_BARRIER_FIELDS_SCRIPT, 1, self.barrier_key(thread_id, step), *args),
            )
        return bool(written)

    async def buffer(
        self,
        thread_id: str,
        step: str,
        member_id: str,
        answer: Any,
        *,
        waiter: Waiter | None = None,
    ) -> BufferResult:
        """Buffer one member's answer into its barrier, idempotently, and report progress.

        The same answer given again changes nothing of the step's answers. Of answers given at the same
        moment, only the last one written reports no member open. The deadlines reported are read
        before the write, so a drive that ends the step once it is written takes none of them away.

        ``waiter``: the run that gives the answer and waits for the step's end, added to the step's waiters in the
        answer's own write, with its pointer, unless one of its chain key is there. A run nested in a call the step
        still waits for cannot wait for the step: the answer's giver is nested where the current context is
        (:func:`~tai42_contract.interactions.chained_lineage`).

        Raises:
            BarrierNotFoundError: The barrier is gone.
            KeyError: ``member_id`` is not a member the barrier expects.
            StepAlreadyResolvedError: The barrier was finalized before the write; nothing is written.
            MemberAnsweredError: The member holds a different answer; nothing is written.
            WaitCycleError: ``waiter`` is nested in a call another open member waits for; nothing is written.
        """
        key = self.barrier_key(thread_id, step)
        encoded = json.dumps(encode_value(answer))
        async with self._client() as client:
            expected_raw, deadlines_raw = await cast(
                "Awaitable[list[str | None]]", client.hmget(key, [_EXPECTED_FIELD, _DEADLINES_FIELD])
            )
            if expected_raw is None:
                raise BarrierNotFoundError(thread_id, step)
            deadlines = _stored_deadlines(key, deadlines_raw)
            expected: dict[str, Any] = json.loads(expected_raw)
            if member_id not in expected:
                raise KeyError(member_id)
            members = list(expected)
            nested_in = [] if waiter is None else _nested_in(members, but=member_id)
            open_positions = await cast(
                "Awaitable[list[int] | int | None]",
                client.eval(
                    BUFFER_SCRIPT,
                    1,
                    key,
                    f"{_OUTPUT_PREFIX}{member_id}",
                    encoded,
                    "" if waiter is None else waiter.chain_key,
                    "" if waiter is None else waiter.encoded(),
                    self.waited_by_prefix,
                    _step_pointer(thread_id, step),
                    json.dumps(nested_in),
                    *(f"{_OUTPUT_PREFIX}{member}" for member in members),
                ),
            )
        if open_positions is None:
            raise StepAlreadyResolvedError(thread_id, step)
        if open_positions == MEMBER_ANSWERED:
            raise MemberAnsweredError(thread_id, step, member_id)
        if isinstance(open_positions, int):
            raise WaitCycleError(thread_id, step, members[-1 - open_positions])
        remaining = [members[position] for position in open_positions]
        return BufferResult(
            present=len(expected) - len(remaining), total=len(expected), remaining=remaining, deadlines=deadlines
        )

    async def add_waiter(self, thread_id: str, step: str, waiter: Waiter) -> None:
        """Add ``waiter`` to the live step's waiters, with its pointer, as :meth:`buffer` does, with no answer.

        Raises:
            BarrierNotFoundError: The step stands no more.
            WaitCycleError: ``waiter`` is nested in a call the step still waits for; nothing is written.
        """
        key = self.barrier_key(thread_id, step)
        async with self._client() as client:
            expected_raw = await cast("Awaitable[str | None]", client.hget(key, _EXPECTED_FIELD))
            if expected_raw is None:
                raise BarrierNotFoundError(thread_id, step)
            members = list(json.loads(expected_raw))
            added = await cast(
                "Awaitable[int | None]",
                client.eval(
                    ADD_WAITER_SCRIPT,
                    1,
                    key,
                    waiter.chain_key,
                    waiter.encoded(),
                    self.waited_by_prefix,
                    _step_pointer(thread_id, step),
                    json.dumps(_nested_in(members)),
                    *(f"{_OUTPUT_PREFIX}{member}" for member in members),
                ),
            )
        if added is None:
            raise BarrierNotFoundError(thread_id, step)
        if added < 0:
            raise WaitCycleError(thread_id, step, members[-1 - added])

    async def remove_waiter(self, thread_id: str, step: str, chain_key: str) -> int | None:
        """Take the waiter of ``chain_key`` off the live step, with its pointer; how many waiters the step has left.

        ``None``, with nothing written, where the step stands no more or lists no such waiter. Of removals made at the
        same moment, only the one that takes the last waiter answers ``0``.
        """
        async with self._client() as client:
            return await cast(
                "Awaitable[int | None]",
                client.eval(
                    REMOVE_WAITER_SCRIPT, 1, self.barrier_key(thread_id, step), chain_key, self.waited_by_prefix
                ),
            )

    def claim(self, thread_id: str, step: str) -> DriveLease:
        """A drive lease on a step, won by entering it (``async with`` or :meth:`DriveLease.acquire`)."""
        return DriveLease(self, thread_id, step)

    async def finalize(
        self,
        lease: DriveLease,
        *,
        member_ids: Sequence[str],
        resolution: Resolution,
        value: Any,
        fields_read: FieldsRead | None = None,
        notes: Any = None,
    ) -> ResolutionRecord:
        """Resolve a step under ``lease``: tombstone its members, store its record, drop its barrier and lease.

        One guarded write: it lands only while ``lease`` still holds the step, and it also
        records the step in its thread's run-resolution index and leaves the thread's live
        set. On success the lease is consumed and its heartbeat stopped. Returns the record written.

        The record lists the step's waiters, none of them served, and the chain key its run was dispatched under.

        ``fields_read``: what the caller read of the consumer fields it ends the step by. A field under its
        prefix, the empty one for all of them, that it does not name refuses the end: nothing is written, and
        ``lease`` still holds the step. A named field's value is not compared.

        ``notes``: what the driver has to say of the end to the runs of its own that wait for it, opaque here and kept
        beside ``value``; ``None`` for nothing.

        Raises:
            ValueError: ``lease`` is of another park index, or the prefix of ``fields_read`` matches a field the
                index owns.
            LeaseLostError: ``lease`` no longer holds the step (or never did).
            BarrierFieldsUnreadError: The barrier holds a field ``fields_read`` did not read.
            ParkIndexCorruptError: ``resolution`` is not a resolution word.
            ParkValueCodecError: ``value`` or ``notes`` cannot be stored.
        """
        keys, args = self._step_end(
            lease,
            member_ids=member_ids,
            resolution=resolution,
            value=value,
            fields_read=fields_read,
            notes=notes,
        )
        waiters, under = await self._end_step(lease, FINALIZE_SCRIPT, keys, args)
        return ResolutionRecord(
            thread_id=lease.thread_id,
            step=lease.step,
            resolution=resolution,
            value=value,
            waiters=decode_waiters(keys[2], waiters),
            under=under or None,
            notes=notes,
        )

    def _step_end(
        self,
        lease: DriveLease,
        *,
        member_ids: Sequence[str],
        resolution: Resolution,
        value: Any,
        fields_read: FieldsRead | None = None,
        notes: Any = None,
    ) -> tuple[list[str], list[str]]:
        """The keys and the arguments a script that ends a step takes for the end of the step ``lease`` holds."""
        validated_resolution(resolution)
        if lease.index is not self:
            raise ValueError("a step is ended under a lease claimed on this park index")
        if fields_read is not None:
            _refuse_index_prefix(fields_read.prefix)
        lease.require_held()
        thread_id, step = lease.thread_id, lease.step
        members = list(member_ids)
        tombstone = json.dumps({RESOLVED_FIELD: True, TOMBSTONE_THREAD_FIELD: thread_id, TOMBSTONE_STEP_FIELD: step})
        keys = [
            self.lease_key(thread_id, step),
            self.barrier_key(thread_id, step),
            self.resolution_key(thread_id, step),
            self.run_resolutions_key(thread_id),
            self.live_set_key(thread_id),
            *(self.entry_key(member) for member in members),
        ]
        args = [
            lease.token,
            str(resolution_ttl_seconds()),
            tombstone,
            resolution,
            json.dumps(encode_value(value)),
            self.waited_by_prefix,
            step,
            json.dumps(members),
            "" if fields_read is None else fields_read.prefix,
            "" if fields_read is None else json.dumps(sorted(fields_read.names)),
            _step_pointer(thread_id, step),
            "" if notes is None else json.dumps(encode_value(notes)),
        ]
        return keys, args

    async def _end_step(
        self,
        lease: DriveLease,
        script: str,
        keys: Sequence[str],
        args: Sequence[str],
        other_steps: Sequence[StepFields] = (),
    ) -> Any:
        """Run a script that ends the step ``lease`` holds, consume ``lease`` where it landed, return what it wrote."""
        async with self._client() as client:
            outcome = await cast("Awaitable[Any]", client.eval(script, len(keys), *keys, *args))
        if outcome == STEP_END_LEASE_LOST:
            raise LeaseLostError(lease.thread_id, lease.step)
        if outcome == STEP_END_FIELDS_UNREAD:
            raise BarrierFieldsUnreadError(lease.thread_id, lease.step)
        if isinstance(outcome, int):
            _refuse_gone_step(outcome, other_steps)
        await lease.mark_consumed()
        return outcome

    async def extend_horizon(self, entry_id: str, expiry_at: datetime | None) -> bool:
        """Grow the TTLs backing ``entry_id`` to outlast ``expiry_at``; never shrink one.

        A LIVE entry grows its own, its barrier's and its thread's live set's TTLs, and its deadline moves
        out to ``expiry_at`` with them, never earlier. A DETACHED
        tombstone (a chain released or claimed but never parked on, whose held run still fires the
        key until its own deadline) has no barrier and no live set, so only its own TTL grows. Returns ``False`` when no
        live entry or detached tombstone backs ``entry_id`` (absent, or a resolved tombstone, which
        keeps the life its step's end left it).
        """
        key = self.entry_key(entry_id)
        async with self._client() as client:
            raw = await client.get(key)
            if raw is None:
                return False
            entry = json.loads(raw)
            if not isinstance(entry, dict):
                return False
            kind = self.tombstone_kind(entry)
            if kind == "detached":
                detached_outcome = await cast(
                    "Awaitable[int]",
                    client.eval(EXTEND_TOMBSTONE_SCRIPT, 1, key, raw, str(entry_ttl_seconds(expiry_at))),
                )
                return detached_outcome == 1
            if kind != "live":
                return False
            thread_id, step = self.entry_coordinates(entry)
            outcome = await cast(
                "Awaitable[int]",
                client.eval(
                    EXTEND_HORIZON_SCRIPT,
                    3,
                    key,
                    self.barrier_key(thread_id, step),
                    self.live_set_key(thread_id),
                    raw,
                    str(entry_ttl_seconds(expiry_at)),
                    str(barrier_ttl_seconds([expiry_at])),
                    entry_id,
                    "" if expiry_at is None else encode_deadline(expiry_at),
                    self.waited_by_prefix,
                ),
            )
        return outcome == 1

    async def extend_step(self, thread_id: str, step: str, ttl_seconds: int) -> bool:
        """Grow a live barrier's and its thread's live set's TTLs to ``ttl_seconds``; never shrink one.

        The step's entries and deadlines stay as they are, and so does the life of a step that depends on it. Returns
        ``False`` (nothing written) when the barrier is gone.
        """
        async with self._client() as client:
            extended = await cast(
                "Awaitable[int]",
                client.eval(
                    EXTEND_STEP_SCRIPT,
                    2,
                    self.barrier_key(thread_id, step),
                    self.live_set_key(thread_id),
                    str(ttl_seconds),
                    self.waited_by_prefix,
                ),
            )
        return bool(extended)

    @staticmethod
    def entry_coordinates(entry: Mapping[str, Any]) -> tuple[str, str]:
        """The ``(thread_id, step)`` a live entry is of.

        Raises:
            ParkIndexCorruptError: ``entry`` carries no step coordinates.
        """
        coordinates = entry.get(_ENTRY_COORDINATES_FIELD)
        if not (
            isinstance(coordinates, list) and len(coordinates) == 2 and all(isinstance(c, str) for c in coordinates)
        ):
            raise ParkIndexCorruptError("park entry carries no step coordinates")
        return coordinates[0], coordinates[1]
