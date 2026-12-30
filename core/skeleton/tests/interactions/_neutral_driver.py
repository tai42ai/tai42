"""A neutral park driver beside the platform: it parks a question's step on its own index, on its own in-process
Redis, and ends or gives the step up with what the test gives it, recording each act the kit asks of it."""

from __future__ import annotations

import contextlib
import functools
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from types import SimpleNamespace
from typing import Any

from fakeredis import aioredis
from tai42_contract.interactions import RunFailed
from tai42_kit.clients.settings import RedisConnectionSettings
from tai42_kit.clients.testing import client_ctx_yielding
from tai42_kit.interactions.park_drivers import ParkGiveUpFailure, register_park_driver
from tai42_kit.interactions.park_index import Barrier, DriveLease, ParkIndex, Waiter

from tai42_skeleton.authz.execution_identity import capture_fire_identity
from tai42_skeleton.interactions import waiter_doors
from tai42_skeleton.interactions.authorization import redelivery_horizon_seconds
from tai42_skeleton.interactions.door_delivery import deliver_run_end
from tai42_skeleton.interactions.kill import abort_parked_step
from tai42_skeleton.interactions.owed_delivery import owe_delivery
from tai42_skeleton.interactions.waiter_frame import waiter_frame
from tai42_skeleton.tools.stage_frames import run_record_frames

GiveUp = Callable[[str, ParkGiveUpFailure], Awaitable[Any]]
OnEnd = Callable[[str, str], Awaitable[Any]]


@dataclass
class NeutralDriver:
    """A driver whose step is one question; an ended step is an aborted ``RunFailed``, ``on_end`` told first (its raise
    stops the end), and a given-up one ends as ``give_up_with`` gives it, else the failure's ``RunFailed``."""

    index: ParkIndex
    continuation_tool: str
    give_up_with: GiveUp | None = None
    on_end: OnEnd | None = None
    ended: list[tuple[str, str]] = field(default_factory=list)
    given_up: list[tuple[str, ParkGiveUpFailure]] = field(default_factory=list)
    asked_to_abort: list[tuple[str, str]] = field(default_factory=list)

    async def park(self, key: str, *, waiter: Waiter | None = None, deadline: datetime | None = None) -> None:
        """Park a step on the one question ``key``; the step and its thread are named ``key``.

        Where ``waiter`` is given, the step's run is the call ``waiter`` made.
        """
        await self.index.persist(
            thread_id=key,
            step=key,
            entries={key: {"run": key}},
            expected={key: None},
            deadlines={key: deadline},
            entry_ttl={key: 1000},
            barrier_ttl=2000,
            waiter=waiter,
            under=None if waiter is None else waiter.chain_key,
        )

    async def end_step(self, lease: DriveLease, barrier: Barrier, reason: str) -> Any:
        self.ended.append((lease.thread_id, reason))
        if self.on_end is not None:
            await self.on_end(lease.thread_id, reason)
        return RunFailed(outcome={"status": "aborted", "reason": reason})

    async def give_up_step(self, lease: DriveLease, barrier: Barrier, failure: ParkGiveUpFailure) -> Any:
        self.given_up.append((lease.thread_id, failure))
        if self.give_up_with is not None:
            return await self.give_up_with(lease.thread_id, failure)
        return RunFailed(outcome=dict(failure.outcome))

    async def abort_live_drive(self, entry: Mapping[str, Any], reason: str) -> None:
        self.asked_to_abort.append((entry["run"], reason))

    async def keep_thread(self, entry: Mapping[str, Any], until: datetime) -> None:
        return

    def horizon_bound(self, entry: Mapping[str, Any]) -> datetime | None:
        return None


def neutral_driver(
    continuation_tool: str = "resume_tool",
    *,
    namespace: str = "neutral:park",
    give_up_with: GiveUp | None = None,
    on_end: OnEnd | None = None,
) -> NeutralDriver:
    """A :class:`NeutralDriver` under ``namespace`` on a Redis of its own, registered with the kit."""
    index = ParkIndex(
        namespace,
        RedisConnectionSettings(redis_url="redis://neutral"),
        client=functools.partial(client_ctx_yielding(aioredis.FakeRedis(decode_responses=True)), object),
    )
    driver = NeutralDriver(index, continuation_tool, give_up_with=give_up_with, on_end=on_end)
    register_park_driver(driver)
    return driver


def fire_identity() -> tuple[str, str] | None:
    """The execution identity bound now, as the interactions facet names it."""
    runs_as, fingerprint = capture_fire_identity()
    return None if runs_as is None else (runs_as, fingerprint)


def park_seams() -> SimpleNamespace:
    """The interactions facet the kit's park acts read, for a test that stands the app in: the platform's horizon,
    every chain key admitted as it is, the platform's own keeping of the doors of the runs that wait, and its own abort
    of one parked step."""
    return SimpleNamespace(
        redelivery_horizon_seconds=redelivery_horizon_seconds,
        chain_keys_admitted=lambda _keys: contextlib.nullcontext(),
        current_fire_identity=fire_identity,
        run_record_frames=run_record_frames,
        deliver_run_end=deliver_run_end,
        record_waiter=waiter_doors.record_waiter,
        keep_waiter=waiter_doors.keep_waiter,
        forget_waiter=waiter_doors.forget_waiter,
        owe_delivery=owe_delivery,
        waiter_frame=waiter_frame,
        abort_parked_step=abort_parked_step,
    )
