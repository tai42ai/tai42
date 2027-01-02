"""The beat's scheduler over a clock the test moves, and the store it reads, on one Redis stand-in.

An act a test places in :class:`Beat` lands while the beat fires, at one named point of the fire.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import fakeredis
import pytest
from tai42_contract.backend import CrontabCadence, IntervalCadence, ScheduleOwnership, ScheduleRecord

from tai42_backend_celery.core.app import celery_app
from tai42_backend_celery.core.beat_scheduler import ProgressReportingScheduler
from tai42_backend_celery.core.entry_firing import ScheduledEntry
from tai42_backend_celery.core.schedule_store import CeleryScheduleStore
from tai42_backend_celery.core.tasks import tool_execution

START = datetime(2031, 5, 1, 12, 20, 0, tzinfo=UTC)
HOUR = 3600.0
HOURLY = IntervalCadence(every=HOUR)
#: At :00 of every hour, 40 minutes after the start.
ON_THE_HOUR = CrontabCadence(minute="0")
TO_THE_HOUR = 2400.0

#: The ownership fields every schedule a test stores carries: the one principal's, access control off.
SCHEDULE_OWNERSHIP = ScheduleOwnership(owner="deployment", visibility="private", enabled=True, shared_with=None)
SCHEDULE_OWNERSHIP_JSON = SCHEDULE_OWNERSHIP.model_dump_json()

#: The ownership fields a listed schedule row carries for :data:`SCHEDULE_OWNERSHIP`.
SCHEDULE_OWNERSHIP_ROW = {
    **SCHEDULE_OWNERSHIP.model_dump(mode="json"),
    "runs_as": None,
    "runs_as_fingerprint": None,
    "transferred_by": None,
    "transferred_at": None,
}


class Beat:
    """The beat's scheduler on a clock of its own, and every job sent, by it or by the store.

    ``sent`` holds each job's ``n`` argument and the seconds since the start it was sent at, and
    ``queues`` the queue each was sent to. ``shown`` holds the text of its keyword arguments each was sent with.
    ``clock_step`` is what each reading of the clock takes.
    """

    def __init__(self) -> None:
        self.now = START
        self.sent: list[tuple[str, float]] = []
        self.jobs: list[tuple[list[Any], dict[str, Any]]] = []
        self.queues: list[str | None] = []
        self.shown: list[str | None] = []
        self.clock_step = timedelta(0)
        self._on_load: dict[str, tuple[int, Callable[[], Awaitable[Any]]]] = {}
        self._on_send: dict[str, Callable[[], Awaitable[Any]]] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        scheduler: Any = ProgressReportingScheduler(celery_app, lazy=True)
        scheduler.lock_key = None
        scheduler.producer = None
        self._scheduler = scheduler

    def read_clock(self) -> datetime:
        self.now += self.clock_step
        return self.now

    @property
    def elapsed(self) -> float:
        return (self.now - START).total_seconds()

    def at(self, seconds: float) -> float:
        """The POSIX timestamp ``seconds`` after the start."""
        return START.timestamp() + seconds

    def record(
        self,
        args: list[Any],
        kwargs: dict[str, Any],
        queue: str | None = None,
        kwargsrepr: str | None = None,
        **_: Any,
    ) -> SimpleNamespace:
        self.jobs.append((list(args), dict(kwargs)))
        self.queues.append(queue)
        self.shown.append(kwargsrepr)
        self.sent.append((kwargs["n"], round(self.elapsed, 2)))
        self._land(self._on_send.pop(kwargs["n"], None))
        return SimpleNamespace(id=f"task-{len(self.jobs)}")

    def place_after_load(self, name: str, load: int, act: Callable[[], Awaitable[Any]]) -> None:
        """Land ``act`` right after the beat's ``load``-th load of ``name`` from now on."""
        self._on_load[name] = (load, act)

    def place_at_send(self, name: str, act: Callable[[], Awaitable[Any]]) -> None:
        """Land ``act`` while the beat sends the job of ``name``."""
        self._on_send[name] = act

    def loaded(self, name: str) -> None:
        if name not in self._on_load:
            return
        load, act = self._on_load.pop(name)
        if load > 1:
            self._on_load[name] = (load - 1, act)
        else:
            self._land(act)

    def _land(self, act: Callable[[], Awaitable[Any]] | None) -> None:
        """Run ``act`` to its end on the test's loop, the beat's thread waiting for it; it takes a millisecond."""
        if act is None:
            return
        assert self._loop is not None

        async def landed() -> None:
            await act()

        asyncio.run_coroutine_threadsafe(landed(), self._loop).result(10)
        self.now += timedelta(milliseconds=1)

    async def run(self, seconds: float) -> None:
        """:meth:`run_until` in a thread of its own, so a placed act can land from the test's loop."""
        self._loop = asyncio.get_running_loop()
        await asyncio.to_thread(self.run_until, seconds)

    def set_up(self) -> None:
        """Store the entries the beat keeps for itself, as its start does."""
        self._scheduler.setup_schedule()

    def tick(self) -> None:
        self._scheduler.tick()

    def run_until(self, seconds: float) -> None:
        """Tick as the beat service does, sleeping what each tick returns, until ``seconds`` after the start."""
        end = START + timedelta(seconds=seconds)
        while self.now < end:
            wait = self._scheduler.tick()
            self.now = min(end, self.now + timedelta(seconds=max(wait, 0.001)))
        self._scheduler.tick()

    def sleep_until(self, seconds: float) -> None:
        """Let the time pass with no beat running."""
        self.now = START + timedelta(seconds=seconds)


def beat_on_one_store(stub_app: Any, monkeypatch: pytest.MonkeyPatch) -> Beat:
    """A beat whose entries and the plugin's reads of them are on one Redis stand-in, its clock the app's."""
    server = fakeredis.FakeServer()
    stub_app.clients.client = fakeredis.FakeAsyncRedis(server=server)
    monkeypatch.setattr(
        celery_app, "redbeat_redis", fakeredis.FakeRedis(server=server, decode_responses=True), raising=False
    )
    monkeypatch.setattr(celery_app, "beat_reporter", lambda *, next_within: None)
    beat = Beat()
    monkeypatch.setattr(celery_app, "now", beat.read_clock)
    monkeypatch.setattr(tool_execution, "apply_async", beat.record)
    load = ScheduledEntry.from_key

    def from_key(key: str, app: Any = None) -> Any:
        entry = load(key, app=app)
        beat.loaded(entry.name)
        return entry

    monkeypatch.setattr(ScheduledEntry, "from_key", from_key)
    return beat


def record(name: str, cadence: IntervalCadence | CrontabCadence, *, paused: bool = False) -> ScheduleRecord:
    return ScheduleRecord(
        name=name,
        target_kind="tool",
        target_name="sample_tool",
        args=[1],
        kwargs={"n": name},
        cadence=cadence,
        paused=paused,
        ownership=SCHEDULE_OWNERSHIP,
    )


async def next_run(store: CeleryScheduleStore, beat: Beat, name: str) -> float:
    """The next run the store lists for ``name``, in seconds after the start."""
    (row,) = [row for row in await store.read_all() if row.name == name]
    assert row.next_run_at_ts is not None
    return row.next_run_at_ts - START.timestamp()
