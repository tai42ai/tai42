"""A neutral driver of the kit's park seams, two of which wait on each other's steps through the platform's tools.

Each driver parks a run's step on its own index. Its chain-delivery tool buffers a fired end into the step parked on
the fired key and, at the step's last answer, ends the step with a value naming what it got, then delivers that end
to the step's own waiters, as any driver does.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from types import SimpleNamespace
from typing import Any

from tai42_contract.interactions import (
    CHAINED_PARK_TOKEN_KEY,
    PARK_COMPLETION_FAILED,
    ChainedResume,
    ParkSignal,
    ResumeBuffered,
    RunDoor,
    RunFailed,
    RunIdentityUnboundError,
    RunTerminalFailed,
    SuspendedInteraction,
    chained_lineage,
    reset_drive_redelivery,
    set_drive_redelivery,
)

from tai42_kit.interactions import park_drivers
from tai42_kit.interactions.park_drivers import ParkGiveUpFailure
from tai42_kit.interactions.park_index import (
    Barrier,
    DriveInProgressError,
    DriveLease,
    ParkIndex,
    ReplacedStep,
    StepFields,
    Waiter,
)
from tai42_kit.interactions.park_wait import buffer_answer, deliver_end, follow_waited_steps, grow_waiters, kill

from .conftest import REDELIVERY_HORIZON_SECONDS


@dataclass
class NeutralDriver:
    """A driver whose run's step ends with what it got; it records each act the kit asks of it."""

    index: ParkIndex
    continuation_tool: str
    bound: datetime | None = None
    kept: list[tuple[str, datetime]] = field(default_factory=list)
    ended: list[tuple[str, str]] = field(default_factory=list)
    given_up: list[str] = field(default_factory=list)
    asked_to_abort: list[tuple[str, str]] = field(default_factory=list)
    keep_raises: Exception | None = None

    @property
    def delivery_tool(self) -> str:
        return f"{self.continuation_tool}_deliver"

    def waiter(self, key: str, *, run: str | None = "run-door") -> Waiter:
        """The waiter the run ``run`` of this driver is, parked on ``key``."""
        return Waiter(ChainedResume(self.delivery_tool, key, ("caller",)), run)

    async def park(
        self,
        thread_id: str,
        members: list[str],
        *,
        deadline: datetime | None = None,
        waiter: Waiter | None = None,
        other_steps: tuple[StepFields, ...] = (),
        entry_ttl: int = 1000,
        under: str | None = None,
        hands_on: tuple[str, ...] = (),
    ) -> str:
        """Park a step of ``thread_id`` on ``members``; its id is the thread's."""
        await self.index.persist(
            thread_id=thread_id,
            step=thread_id,
            entries={member: {"run": thread_id} for member in members},
            expected=dict.fromkeys(members),
            deadlines=dict.fromkeys(members, deadline),
            entry_ttl=dict.fromkeys(members, entry_ttl),
            barrier_ttl=2000,
            waiter=waiter,
            other_steps=other_steps,
            under=under,
            hands_on=hands_on,
        )
        return thread_id

    async def park_again(
        self,
        thread_id: str,
        step: str,
        members: list[str],
        deadline: datetime | None,
        *,
        over: str | None = None,
        hands_on: tuple[str, ...] = (),
    ) -> Any:
        """Park the run of ``thread_id`` on ``members`` as step ``step``, over its live step ``over``, by default its
        first.

        The step's waiters, and this one where a member is another run's, are grown after the write.
        """
        value = SuspendedInteraction(interaction_id=members[0], expiry_at=deadline, interaction_ids=members)
        async with self.index.claim(thread_id, over or thread_id) as lease:
            barrier = await self.index.read_barrier(thread_id, over or thread_id)
            assert barrier is not None
            await self.index.persist(
                thread_id=thread_id,
                step=step,
                entries={member: {"run": thread_id} for member in members},
                expected=dict.fromkeys(members),
                deadlines=dict.fromkeys(members, deadline),
                entry_ttl=dict.fromkeys(members, 1000),
                barrier_ttl=2000,
                replaces=ReplacedStep(lease, list(barrier.expected), value),
                hands_on=hands_on,
            )
        await follow_waited_steps(self.index, thread_id, step)
        await grow_waiters(self.index, thread_id, step, deadline)
        return value

    async def end_step(self, lease: DriveLease, barrier: Barrier, reason: str) -> RunFailed:
        self.ended.append((lease.thread_id, reason))
        return RunFailed(outcome={"aborted": lease.thread_id, "reason": reason})

    async def give_up_step(self, lease: DriveLease, barrier: Barrier, failure: ParkGiveUpFailure) -> Any:
        self.given_up.append(lease.thread_id)
        return RunFailed(outcome={"given_up": lease.thread_id, **failure.outcome})

    async def abort_live_drive(self, entry: Mapping[str, Any], reason: str) -> None:
        self.asked_to_abort.append((entry["run"], reason))

    async def keep_thread(self, entry: Mapping[str, Any], until: datetime) -> None:
        if self.keep_raises is not None:
            raise self.keep_raises
        self.kept.append((entry["run"], until))

    def horizon_bound(self, entry: Mapping[str, Any]) -> datetime | None:
        return self.bound

    async def answer(self, key: str, value: Any) -> Any:
        """Buffer ``value`` for ``key``, as an answer or a fired end; at the step's last answer end it and deliver."""
        entry = await self.index.read_entry(key)
        assert entry is not None, key
        if self.index.tombstone_kind(entry) == "resolved":
            record = await self.index.read_tombstone_resolution(entry)
            assert record is not None
            return await deliver_end(self.index, record)
        thread_id, step = self.index.entry_coordinates(entry)
        progress = await buffer_answer(self.index, thread_id, step, key, value)
        if progress.remaining:
            return ResumeBuffered(remaining_ids=progress.remaining)
        async with self.index.claim(thread_id, step) as lease:
            barrier = await self.index.read_barrier(thread_id, step)
            assert barrier is not None
            record = await self.index.finalize(
                lease,
                member_ids=list(barrier.expected),
                resolution="terminal",
                value={"run": thread_id, "got": barrier.outputs},
                fields_read=barrier.fields_read(),
            )
        return await deliver_end(self.index, record)


@dataclass
class Platform:
    """The platform as the kit's acts reach it: each fire, the keys admitted around it, the waiter it runs as and
    where that is nested, each end delivered and the waiter whose door it went to, each wait a waiter came
    to, each end of a waiter whose identity it ``refused``, the doors it holds, each with its wait, how often it was
    told that a delivery is still owed, each step it was told to abort, by its question, and those of them a live drive
    turned away."""

    drivers: dict[str, NeutralDriver] = field(default_factory=dict)
    fired: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    admitted: list[tuple[str, ...]] = field(default_factory=list)
    frames: list[str | None] = field(default_factory=list)
    nested: list[tuple[str, ...]] = field(default_factory=list)
    refused: set[str] = field(default_factory=set)
    unbound: list[tuple[Any, str, str]] = field(default_factory=list)
    delivered: list[tuple[Any, str]] = field(default_factory=list)
    reported_waits: list[tuple[Any, str]] = field(default_factory=list)
    doors: dict[str, tuple[RunDoor, datetime | None]] = field(default_factory=dict)
    waits: list[tuple[str, datetime | None]] = field(default_factory=list)
    forgotten: list[str] = field(default_factory=list)
    owed: int = 0
    aborted: list[tuple[str, str]] = field(default_factory=list)
    aborts_owed: dict[str, str] = field(default_factory=dict)
    raise_once: set[str] = field(default_factory=set)
    _admitted_now: tuple[str, ...] = ()
    _going_on_as: str | None = None

    @contextlib.contextmanager
    def chain_keys_admitted(self, keys: Any) -> Iterator[None]:
        self._admitted_now = tuple(keys)
        try:
            yield
        finally:
            self._admitted_now = ()

    async def record_waiter(self, chain_key: str, door: RunDoor, *, until: datetime | None) -> None:
        self.doors[chain_key] = (door, until)

    async def keep_waiter(self, chain_key: str, *, until: datetime | None) -> None:
        self.waits.append((chain_key, until))

    async def forget_waiter(self, chain_key: str) -> None:
        self.forgotten.append(chain_key)

    def owe_delivery(self) -> None:
        self.owed += 1

    async def abort_parked_step(self, interaction_id: str, *, reason: str) -> bool:
        self.aborted.append((interaction_id, reason))
        self.aborts_owed[interaction_id] = reason
        with contextlib.suppress(DriveInProgressError):
            await self.redeliver_abort(interaction_id)
        return True

    async def redeliver_abort(self, interaction_id: str) -> None:
        """End the step asked to be aborted; what a live drive turns away stays owed."""
        entries = [await driver.index.read_entry(interaction_id) for driver in self.drivers.values()]
        [tool] = [
            driver.continuation_tool
            for driver, entry in zip(self.drivers.values(), entries, strict=True)
            if entry is not None
        ]
        await kill(interaction_id, self.aborts_owed[interaction_id], continuation_tool=tool, run_delivery_id=None)
        del self.aborts_owed[interaction_id]

    @contextlib.asynccontextmanager
    async def waiter_frame(self, chain_key: str, *, unbound: bool = False) -> AsyncIterator[None]:
        if chain_key in self.refused and not unbound:
            raise RunIdentityUnboundError(f"{chain_key} is refused")
        around, self._going_on_as = self._going_on_as, chain_key
        redelivery = set_drive_redelivery(True)
        try:
            yield
        finally:
            reset_drive_redelivery(redelivery)
            self._going_on_as = around

    async def deliver_run_end(
        self, end: Any, chain_key: str, *, refusal: RunIdentityUnboundError | None = None
    ) -> None:
        assert self._going_on_as == chain_key
        if refusal is not None:
            self.unbound.append((end, chain_key, str(refusal)))
            return
        (self.reported_waits if isinstance(end, ParkSignal) else self.delivered).append((end, chain_key))

    async def run_tool(
        self, tool: str, payload: dict[str, Any], *, continues_chain: Any = None, raise_failed_result: bool = False
    ) -> Any:
        key = payload[CHAINED_PARK_TOKEN_KEY]
        self.fired.append((key, payload))
        self.admitted.append(self._admitted_now)
        self.frames.append(self._going_on_as)
        self.nested.append(chained_lineage())
        if key in self.raise_once:
            self.raise_once.discard(key)
            raise ConnectionError(f"the tool of {key} is out of reach")
        driver = self.drivers[tool]
        if payload["status"] == PARK_COMPLETION_FAILED:
            value: Any = {"failed": payload["result"]}
        else:
            value = payload["result"]
        end = await driver.answer(key, value)
        if isinstance(end, RunFailed):
            raise RunTerminalFailed(end.outcome, run_delivery_id=end.run_delivery_id)
        return end

    def app(self) -> SimpleNamespace:
        interactions = SimpleNamespace(
            redelivery_horizon_seconds=lambda: REDELIVERY_HORIZON_SECONDS,
            chain_keys_admitted=self.chain_keys_admitted,
            current_fire_identity=lambda: ("alice", "fp"),
            run_record_frames=lambda: (),
            record_waiter=self.record_waiter,
            keep_waiter=self.keep_waiter,
            forget_waiter=self.forget_waiter,
            owe_delivery=self.owe_delivery,
            waiter_frame=self.waiter_frame,
            deliver_run_end=self.deliver_run_end,
            abort_parked_step=self.abort_parked_step,
        )
        return SimpleNamespace(interactions=interactions, tools=SimpleNamespace(run_tool=self.run_tool))

    def register(self, driver: NeutralDriver) -> NeutralDriver:
        self.drivers[driver.delivery_tool] = driver
        park_drivers.register_park_driver(driver)
        return driver
