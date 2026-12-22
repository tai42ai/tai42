"""An act on a schedule that meets the beat's fire of it: the act lands first and wins, or finds the fire done.

Each act is placed at one point of the fire: after the beat loaded the entries it selected, or inside
the claim of the fire, between its read of the entry and its write.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
import redis.asyncio.client
import redis.client
import redis.exceptions
from tai42_contract.backend import IntervalCadence

from tai42_backend_celery.core.schedule_store import CeleryScheduleStore

from ._beat_clock import HOUR, HOURLY, Beat, next_run, record

_TEN_MINUTES = IntervalCadence(every=600)

#: The load of the entry each placement follows: the beat's own, then the claim's.
_PLACED = pytest.mark.parametrize("load", [1, 2], ids=["after-the-load", "inside-the-claim"])

type _Act = Callable[[CeleryScheduleStore, Beat, str], Awaitable[Any]]


async def _set_next_run(store: CeleryScheduleStore, beat: Beat, name: str) -> None:
    assert await store.update(name, cadence=None, next_run_at_ts=beat.at(HOUR + 100.5)) is True


async def _new_cadence(store: CeleryScheduleStore, beat: Beat, name: str) -> None:
    assert await store.update(name, cadence=_TEN_MINUTES, next_run_at_ts=None) is True


async def _replace(store: CeleryScheduleStore, beat: Beat, name: str) -> None:
    await store.write(record(name, _TEN_MINUTES))


_MOVES = pytest.mark.parametrize(
    ("act", "listed", "sent_at"),
    [
        (_set_next_run, HOUR + 100, HOUR + 100.5),
        (_new_cadence, HOUR + 600, HOUR + 600),
        (_replace, HOUR + 600, HOUR + 600),
    ],
    ids=["next-run-set", "new-cadence", "replaced"],
)


@_PLACED
@_MOVES
async def test_a_schedule_moved_as_it_fires_is_sent_at_its_new_time_alone(
    store: CeleryScheduleStore, beat: Beat, act: _Act, listed: float, sent_at: float, load: int
) -> None:
    await store.write(record("job", HOURLY))
    beat.sleep_until(HOUR)
    beat.place_after_load("job", load, lambda: act(store, beat, "job"))

    await beat.run(HOUR)

    assert beat.sent == []
    assert await next_run(store, beat, "job") == listed
    await beat.run(sent_at + 1)
    assert beat.sent == [("job", sent_at)]


@_PLACED
@pytest.mark.parametrize("paused", [False, True], ids=["running", "paused"])
async def test_a_schedule_deleted_as_it_fires_leaves_nothing_and_is_not_sent(
    stub_app: Any, store: CeleryScheduleStore, beat: Beat, paused: bool, load: int
) -> None:
    await store.write(record("job", HOURLY, paused=paused))
    beat.sleep_until(HOUR)
    beat.place_after_load("job", load, lambda: store.delete("job"))

    await beat.run(HOUR)

    assert await store.read_all() == []
    assert await store.exists("job") is False
    assert await stub_app.clients.client.keys("*") == []
    await beat.run(2 * HOUR + 1)
    assert beat.sent == []


@_PLACED
async def test_a_schedule_paused_as_it_fires_is_not_sent(store: CeleryScheduleStore, beat: Beat, load: int) -> None:
    await store.write(record("job", HOURLY))
    beat.sleep_until(HOUR)
    beat.place_after_load("job", load, lambda: store.set_paused("job", True))

    await beat.run(HOUR)

    (row,) = await store.read_all()
    assert row.paused is True
    assert await next_run(store, beat, "job") == 2 * HOUR
    assert beat.sent == []


@_MOVES
async def test_an_act_on_the_second_of_two_due_schedules_while_the_first_fires_changes_the_second_alone(
    store: CeleryScheduleStore, beat: Beat, act: _Act, listed: float, sent_at: float
) -> None:
    await store.write(record("first", HOURLY))
    await store.write(record("second", HOURLY))
    beat.sleep_until(HOUR)
    beat.place_at_send("first", lambda: act(store, beat, "second"))

    await beat.run(HOUR)

    assert beat.sent == [("first", HOUR)]
    assert await next_run(store, beat, "first") == 2 * HOUR
    assert await next_run(store, beat, "second") == listed
    await beat.run(sent_at + 1)
    assert beat.sent == [("first", HOUR), ("second", sent_at)]


async def test_a_tick_after_any_call_of_a_replacing_write_does_not_send_the_schedule(
    store: CeleryScheduleStore, beat: Beat, monkeypatch: pytest.MonkeyPatch
) -> None:
    await store.write(record("job", HOURLY))
    beat.sleep_until(3000)
    calls: list[str] = []
    ticking = False

    def tick_after(call: str) -> None:
        nonlocal ticking
        if ticking:
            return
        calls.append(call)
        ticking = True
        try:
            beat.tick()
        finally:
            ticking = False

    def ticking_after(owner: Any, method: str) -> None:
        real = getattr(owner, method)

        def sync_call(self: Any, *args: Any, **kwargs: Any) -> Any:
            out = real(self, *args, **kwargs)
            tick_after(method)
            return out

        async def async_call(self: Any, *args: Any, **kwargs: Any) -> Any:
            out = await real(self, *args, **kwargs)
            await asyncio.to_thread(tick_after, method)
            return out

        monkeypatch.setattr(owner, method, async_call if asyncio.iscoroutinefunction(real) else sync_call)

    ticking_after(redis.asyncio.client.Redis, "execute_command")
    ticking_after(redis.asyncio.client.Pipeline, "execute")
    ticking_after(redis.client.Pipeline, "execute")

    await store.write(record("job", IntervalCadence(every=1.5)))

    assert beat.sent == []
    assert calls == ["execute"]


@pytest.mark.parametrize(("paused", "sent"), [(False, [HOUR, 2 * HOUR]), (True, [])], ids=["running", "paused"])
async def test_a_claim_whose_reply_was_lost_is_known_as_the_beat_s_own_and_its_run_is_sent_once(
    store: CeleryScheduleStore, beat: Beat, monkeypatch: pytest.MonkeyPatch, paused: bool, sent: list[float]
) -> None:
    await store.write(record("job", HOURLY, paused=paused))
    beat.sleep_until(HOUR)
    execute = redis.client.Pipeline._execute_transaction
    lost: list[int] = []

    def reply_lost(self: Any, connection: Any, commands: Any, raise_on_error: bool) -> Any:
        watching = self.watching
        out = execute(self, connection, commands, raise_on_error)
        if watching and commands and not lost:
            lost.append(len(commands))
            # What the server applied stays unknown: the client still counts itself as watching.
            self.watching = True
            raise redis.exceptions.ConnectionError("the connection dropped before the reply was read")
        return out

    monkeypatch.setattr(redis.client.Pipeline, "_execute_transaction", reply_lost)

    await beat.run(HOUR)

    assert lost == [2]
    assert beat.sent == [("job", at) for at in sent[:1]]
    assert await next_run(store, beat, "job") == 2 * HOUR
    await beat.run(2 * HOUR + 1)
    assert beat.sent == [("job", at) for at in sent]


_RUN_STATE = ["HSET", "ZADD"]


@pytest.mark.parametrize(
    ("act", "written"),
    [
        (_replace, ["HSET", "HSET", *_RUN_STATE, "SREM"]),
        (_new_cadence, ["HSET", *_RUN_STATE]),
        (lambda store, beat, name: store.set_paused(name, False), ["HSET", *_RUN_STATE]),
        (lambda store, beat, name: store.delete(name), ["HEXISTS", "ZREM", "DEL"]),
    ],
    ids=["replace", "new-cadence", "resume", "delete"],
)
async def test_an_act_writes_a_schedule_and_its_run_in_one_transaction(
    store: CeleryScheduleStore, beat: Beat, monkeypatch: pytest.MonkeyPatch, act: _Act, written: list[str]
) -> None:
    await store.write(record("job", HOURLY, paused=True))
    beat.sleep_until(HOUR + 1)
    transactions: list[list[str]] = []
    execute = redis.asyncio.client.Pipeline._execute_transaction

    async def recorded(self: Any, connection: Any, commands: Any, raise_on_error: bool) -> Any:
        transactions.append([args[0] for args, _ in commands])
        return await execute(self, connection, commands, raise_on_error)

    monkeypatch.setattr(redis.asyncio.client.Pipeline, "_execute_transaction", recorded)

    await act(store, beat, "job")

    assert transactions[-1] == written
