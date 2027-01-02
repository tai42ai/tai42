"""The write exclusion: every ``ConfigService`` write holds it from its first store read to its persist.

The exclusion is the process-wide config-write lock, then the config store's exclusive write
span. A settings-profile apply holds both across its build, so no other write lands between the
profile's last validation and its env persist, and a profile apply waits for a write already in
its span. Both are released before the reload and broadcast tail. A write waiting for either is
recorded on its generation the way a reload-gate waiter is, so a retire the holder drives neither
counts it against the drain budget nor severs it. A write validates its ``!ENV`` markers against
the env the store converges every worker to.
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from typing import Any

import pytest
from tai42_kit.process_lock import ProcessLock
from tai42_kit.time_testing import WAIT_TIMEOUT_S, park_until, park_until_blocking, poll_until, wait_reached

from tai42_skeleton.app import admission as admission_mod
from tai42_skeleton.app import applied_env
from tai42_skeleton.app.admission import Admission
from tai42_skeleton.app.bus.models import FleetResult, LocalApplyResult
from tai42_skeleton.app.bus.ops import FleetOp
from tai42_skeleton.app.epoch import Epoch
from tai42_skeleton.config.deployment_env import DeploymentOwnership
from tai42_skeleton.config.service import service as service_mod

from .._fakes.bus import FakeBus
from ._write_lock_world import (
    GONE_MARKER,
    CountingSpanStore,
    LoggingStore,
    WriteLockWorld,
    add_gone_marker,
    m_server_manifest,
    set_secret_marker,
    write_doors,
)
from .fake_pipeline import FakeConfigStore, FakeReloadAdmin


def _add_gone_marker_and_repick(document: dict[str, Any]) -> None:
    # Repicking the ``m`` server's tool runs the held-unpick listing.
    add_gone_marker(document)
    document["mcp"][0]["include"] = ["m__z"]


async def test_every_write_entry_waits_for_a_profile_apply_to_persist(monkeypatch: pytest.MonkeyPatch) -> None:
    world = WriteLockWorld(monkeypatch)
    entered, release = asyncio.Event(), asyncio.Event()
    profile = asyncio.create_task(
        world.apply_profile(world.service(), {"M_PICK": "m__b"}, world.build(entered=entered, release=release))
    )
    await wait_reached(entered, "the profile apply's build")

    admin = FakeReloadAdmin()
    writer = world.service(admin=admin)

    async def prepare(_stored: dict[str, str]) -> tuple[dict[str, str], Callable[[dict[str, Any]], None]]:
        return {"SEC": "s"}, set_secret_marker

    writes = [
        asyncio.create_task(writer.apply_change(add_gone_marker)),
        asyncio.create_task(writer.apply_replace(m_server_manifest("http://y"))),
        asyncio.create_task(writer.apply_env_change({"OTHER": "v"})),
        asyncio.create_task(writer.apply_env_and_change(prepare)),
    ]
    release.set()
    await profile
    marker_write, *others = await asyncio.gather(*writes, return_exceptions=True)

    # The marker on ``M_GONE`` was validated against the env the profile applied.
    assert isinstance(marker_write, ValueError)
    assert "markers dangling" in str(marker_write)
    assert "M_GONE" in str(marker_write)
    for result in others:
        assert not isinstance(result, BaseException), result
    assert world.log == ["replace_env", "replace_manifest", "write_env", "write_env", "mutate_manifest"]
    assert world.store.env_writes[0] == {"M_PICK": "m__b"}
    assert admin.calls == 3


async def test_a_profile_apply_waits_for_a_write_inside_its_listing(monkeypatch: pytest.MonkeyPatch) -> None:
    world = WriteLockWorld(monkeypatch)
    profiler = world.service()
    validate_replace = profiler._validate_replace

    def logged_validate_replace(
        env: dict[str, str], ownership: DeploymentOwnership, inputs: Any, *, puts_back_what_stood: bool
    ) -> None:
        world.log.append("validate_replace")
        validate_replace(env, ownership, inputs, puts_back_what_stood=puts_back_what_stood)

    monkeypatch.setattr(profiler, "_validate_replace", logged_validate_replace)
    lock = _PublishingProcessLock()
    monkeypatch.setattr(service_mod, "_config_write_lock", lock)
    profile: list[asyncio.Task[Any]] = []

    async def start_profile_apply() -> None:
        world.during = None
        profile.append(asyncio.create_task(world.apply_profile(profiler, {"M_PICK": "m__b"}, world.build())))
        # The profile apply reached the lock the change holds.
        await poll_until(lambda: lock.entries == 2)

    world.during = start_profile_apply
    await world.service().apply_change(_add_gone_marker_and_repick)

    with pytest.raises(ValueError, match=r"markers dangling .*M_GONE"):
        await profile[0]
    assert world.log == ["mutate_manifest", "validate_replace"]
    assert world.builds == []


class _PublishingProcessLock(ProcessLock):
    """The config-write lock with its entries counted: ``entries`` is how many holders reached it."""

    def __init__(self) -> None:
        super().__init__()
        self.entries = 0

    @asynccontextmanager
    async def held(self) -> AsyncIterator[None]:
        self.entries += 1
        async with super().held():
            yield


def _write_lock_held() -> bool:
    return service_mod._config_write_lock.locked


class _LockProbingBus(FakeBus):
    """A bus recording, at each publish, whether the config-write lock is held."""

    def __init__(self) -> None:
        super().__init__()
        self.held_at_publish: list[bool] = []

    async def publish(
        self,
        op: FleetOp,
        targets: list[str] | None,
        local: LocalApplyResult | None,
        *,
        expected_at_start: dict[str, int] | None = None,
        sent: asyncio.Future[None] | None = None,
    ) -> FleetResult:
        self.held_at_publish.append(_write_lock_held())
        return await super().publish(op, targets, local, expected_at_start=expected_at_start, sent=sent)


async def test_the_lock_is_held_through_every_build_and_free_during_every_broadcast(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = WriteLockWorld(monkeypatch)
    held_at_build: list[bool] = []
    admin = FakeReloadAdmin(during_reload=lambda: held_at_build.append(_write_lock_held()))
    bus = _LockProbingBus()
    service = world.service(admin=admin, bus=bus)

    async def prepare(_stored: dict[str, str]) -> tuple[dict[str, str], Callable[[dict[str, Any]], None]]:
        return {"SEC": "s"}, set_secret_marker

    await service.apply_change(add_gone_marker)
    await service.apply_replace(m_server_manifest("http://y"))
    await service.apply_env_change({"OTHER": "v"})
    await service.apply_env_and_change(prepare)
    await world.apply_profile(service, {"M_PICK": "m__b", "M_GONE": "1", "SEC": "s"}, world.build())

    assert held_at_build == [True, True, True, True, True]
    assert bus.held_at_publish == [False, False, False, False, False]


async def test_a_write_waiting_for_the_lock_is_recorded_as_waiting_on_its_generation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = WriteLockWorld(monkeypatch)
    holding, proceed = asyncio.Event(), asyncio.Event()

    async def held_prepare(_stored: dict[str, str]) -> tuple[dict[str, str], Callable[[dict[str, Any]], None]]:
        holding.set()
        await park_until(proceed)
        return {}, lambda _document: None

    holder = asyncio.create_task(world.service().apply_env_and_change(held_prepare))
    await wait_reached(holding, "the holder's prepare")

    serving = Epoch(number=0)
    serving.admit()
    request = Admission(epoch=serving, kind="served_request")
    seen: list[tuple[bool, bool, int]] = []

    async def listing() -> None:
        seen.append((admission_mod.current_admission() is request, request in serving.waiting, serving.in_flight))

    world.during = listing
    token = admission_mod._admission.set(request)
    try:
        blocked = asyncio.create_task(world.service().apply_env_change({"M_PICK": "m__b"}))
    finally:
        admission_mod._admission.reset(token)
    await poll_until(lambda: request in serving.waiting)
    assert serving.in_flight == 0
    proceed.set()
    await holder
    await blocked
    # The write's held-unpick check lists once it holds the lock, counted in flight again.
    assert seen
    assert set(seen) == {(True, False, 1)}


_PERSISTS = {"mutate_manifest", "replace_manifest", "write_env", "replace_env"}


class _EventBus(FakeBus):
    """A bus appending ``publish`` to the store's event list at each publish."""

    def __init__(self, events: list[str]) -> None:
        super().__init__()
        self._events = events

    async def publish(
        self,
        op: FleetOp,
        targets: list[str] | None,
        local: LocalApplyResult | None,
        *,
        expected_at_start: dict[str, int] | None = None,
        sent: asyncio.Future[None] | None = None,
    ) -> FleetResult:
        self._events.append("publish")
        return await super().publish(op, targets, local, expected_at_start=expected_at_start, sent=sent)


async def test_every_write_entry_holds_the_store_span_from_its_first_read_through_its_persist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = WriteLockWorld(monkeypatch)
    events = world.store.events
    admin = FakeReloadAdmin(during_reload=lambda: events.append("build"))
    service = world.service(admin=admin, bus=_EventBus(events))

    for name, door in write_doors(world, service).items():
        events.clear()
        await door()
        assert events[0] == "exclusive_write:enter", (name, events)
        assert events.count("exclusive_write:enter") == 1, (name, events)
        span_exit = events.index("exclusive_write:exit")
        persists = [index for index, event in enumerate(events) if event in _PERSISTS]
        assert persists, (name, events)
        assert max(persists) < span_exit, (name, events)
        assert events.index("build") < min(persists), (name, events)
        assert events.index("publish") > span_exit, (name, events)


class _BlockingSpanStore(LoggingStore):
    """A store whose exclusive write span blocks its thread until ``release`` is set."""

    def __init__(self, log: list[str], **kwargs: Any) -> None:
        super().__init__(log, **kwargs)
        self.blocked = threading.Event()
        self.release = threading.Event()

    @contextmanager
    def exclusive_write(self) -> Iterator[None]:
        self.blocked.set()
        if not self.release.wait(WAIT_TIMEOUT_S):
            raise TimeoutError("the test never released the span")
        yield


async def test_a_write_blocked_on_the_store_span_is_recorded_as_waiting_on_its_generation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = WriteLockWorld(monkeypatch)
    store = _BlockingSpanStore(world.log, manifest=m_server_manifest(), env={"M_PICK": "m__a", "M_GONE": "1"})
    world.store = store
    serving = Epoch(number=0)
    serving.admit()
    request = Admission(epoch=serving, kind="served_request")
    seen: list[tuple[bool, bool, int]] = []

    async def listing() -> None:
        seen.append((admission_mod.current_admission() is request, request in serving.waiting, serving.in_flight))

    world.during = listing
    token = admission_mod._admission.set(request)
    try:
        blocked = asyncio.create_task(world.service().apply_env_change({"M_PICK": "m__b"}))
    finally:
        admission_mod._admission.reset(token)
    try:
        assert await asyncio.to_thread(store.blocked.wait, WAIT_TIMEOUT_S), "the write never entered the store span"
        assert request in serving.waiting
        assert serving.in_flight == 0
    finally:
        store.release.set()
    await blocked
    # Once it holds the span the write is ordinary in-flight work again.
    assert seen
    assert set(seen) == {(True, False, 1)}
    assert request not in serving.waiting


async def test_a_store_refusing_its_span_fails_every_write_entry_before_any_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = WriteLockWorld(monkeypatch)
    world.store = LoggingStore(
        world.log,
        manifest=m_server_manifest(),
        env={"M_PICK": "m__a", "M_GONE": "1"},
        refuse_exclusive=OSError("the config store is unreachable"),
    )
    service = world.service()

    for name, door in write_doors(world, service).items():
        with pytest.raises(OSError, match="unreachable"):
            await door()
        assert world.store.events == [], name
    assert world.store.persisted == []
    assert world.store.env_writes == []


def _stale_world(monkeypatch: pytest.MonkeyPatch, manifest: dict[str, Any]) -> WriteLockWorld:
    """A world whose store no longer holds ``M_GONE``, which this process applied and still has.

    ``M_SYSTEM`` is process env the store never owned and no env apply set.
    """
    world = WriteLockWorld(monkeypatch)
    monkeypatch.setenv("M_SYSTEM", "m__c")
    monkeypatch.setattr(applied_env, "_loaded_env_keys", set())
    applied_env._apply_env({"M_PICK": "m__a", "M_GONE": "1"}, DeploymentOwnership())
    assert "M_GONE" in applied_env.applied_env_keys()
    world.store.manifest = manifest
    world.store.env = {"M_PICK": "m__a"}
    return world


def _system_marker(document: dict[str, Any]) -> None:
    document["mcp"][0]["config"]["headers"] = {"X-System": "!ENV ${M_SYSTEM}"}


def _with_headers(headers: dict[str, str]) -> dict[str, Any]:
    document = m_server_manifest()
    document["mcp"][0]["config"]["headers"] = headers
    return document


async def test_a_manifest_marker_on_a_key_the_store_dropped_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    world = _stale_world(monkeypatch, m_server_manifest())
    service = world.service()

    with pytest.raises(ValueError, match=r"markers dangling .*M_GONE"):
        await service.apply_change(add_gone_marker)
    assert world.store.persisted == []

    await service.apply_change(_system_marker)
    assert world.store.manifest["mcp"][0]["config"]["headers"] == {"X-System": "!ENV ${M_SYSTEM}"}


async def test_an_env_write_over_a_marker_on_a_key_the_store_dropped_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = _stale_world(monkeypatch, _with_headers(dict(GONE_MARKER)))
    with pytest.raises(ValueError, match=r"markers dangling .*M_GONE"):
        await world.service().apply_env_change({"OTHER": "v"})
    assert world.store.env_writes == []

    world = _stale_world(monkeypatch, _with_headers({"X-System": "!ENV ${M_SYSTEM}"}))
    await world.service().apply_env_change({"OTHER": "v"})
    assert world.store.env_writes == [{"OTHER": "v"}]


async def test_a_profile_over_a_marker_on_a_key_the_store_dropped_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = _stale_world(monkeypatch, _with_headers(dict(GONE_MARKER)))
    with pytest.raises(ValueError, match=r"markers dangling .*M_GONE"):
        await world.apply_profile(world.service(), {"M_PICK": "m__b"}, world.build())
    assert world.builds == []
    assert world.store.env_writes == []

    world = _stale_world(monkeypatch, _with_headers({"X-System": "!ENV ${M_SYSTEM}"}))
    await world.apply_profile(world.service(), {"M_PICK": "m__b"}, world.build())
    assert world.store.env_writes == [{"M_PICK": "m__b"}]


def _spans_never_overlap(events: list[str]) -> list[list[str]]:
    """Split ``events`` into the spans it records, asserting no span enters before the last one exited."""
    spans: list[list[str]] = []
    current: list[str] | None = None
    for event in events:
        if event == "exclusive_write:enter":
            assert current is None, f"a span entered while another was held: {events}"
            current = []
        elif event == "exclusive_write:exit":
            assert current is not None, events
            spans.append(current)
            current = None
        else:
            assert current is not None, f"{event} ran outside a span: {events}"
            current.append(event)
    assert current is None, events
    return spans


class _ForeignHolder:
    """Holds the store's span on its own thread, as another process sharing the store would."""

    def __init__(self, store: FakeConfigStore) -> None:
        self._store = store
        self._holding = threading.Event()
        self.release = threading.Event()
        self._thread = threading.Thread(target=self._hold, daemon=True)

    def _hold(self) -> None:
        with self._store.span_lock:
            self._holding.set()
            park_until_blocking(self.release)

    def start(self) -> None:
        self._thread.start()
        assert self._holding.wait(WAIT_TIMEOUT_S), "the foreign holder never took the span"

    def holding(self) -> bool:
        return self._thread.is_alive()


async def _await_semaphore(semaphore: threading.Semaphore) -> None:
    assert await asyncio.to_thread(semaphore.acquire, timeout=WAIT_TIMEOUT_S), "the span was never reached"


async def test_a_writer_cancelled_on_entry_returns_promptly_and_the_next_writer_waits_for_the_span(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = WriteLockWorld(monkeypatch)
    store = CountingSpanStore(world.log, manifest=m_server_manifest(), env={"M_PICK": "m__a", "M_GONE": "1"})
    world.store = store
    foreign = _ForeignHolder(store)
    foreign.start()
    try:
        first = asyncio.create_task(world.service().apply_change(add_gone_marker))
        await _await_semaphore(store.entering)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            async with asyncio.timeout(WAIT_TIMEOUT_S):
                await first
        assert foreign.holding()

        second = asyncio.create_task(world.service().apply_env_change({"OTHER": "v"}))
        await _await_semaphore(store.entering)
        assert not second.done()
        assert store.events == [], "a writer entered the span while another holder held it"
        assert world.log == []
    finally:
        foreign.release.set()
    await second
    await _await_semaphore(store.exited)
    await _await_semaphore(store.exited)

    # The abandoned span is entered and exited with nothing inside it; the second writer reads
    # and persists inside its own span, and the two are never held at once.
    abandoned, written = sorted(_spans_never_overlap(store.events), key=len)
    assert abandoned == []
    assert written[-1] == "write_env"
    assert "read_env" in written
    assert world.log == ["write_env"]
    assert store.env_writes == [{"OTHER": "v"}]


async def test_a_writer_cancelled_again_during_its_exit_returns_only_once_the_span_is_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = WriteLockWorld(monkeypatch)
    store = CountingSpanStore(world.log, manifest=m_server_manifest(), env={"M_PICK": "m__a", "M_GONE": "1"})
    world.store = store
    inside = asyncio.Event()

    async def listing() -> None:
        world.during = None
        inside.set()
        await asyncio.Event().wait()

    world.during = listing
    store.hold_next_exit = True
    first = asyncio.create_task(world.service().apply_env_change({"M_PICK": "m__b"}))
    await wait_reached(inside, "the writer's listing")
    first.cancel()
    assert await asyncio.to_thread(store.exiting.wait, WAIT_TIMEOUT_S), "the span's exit never started"
    first.cancel()
    second = asyncio.create_task(world.service().apply_env_change({"OTHER": "v"}))
    try:
        assert not first.done(), "the writer returned while its span's exit was still running"
        assert store.events.count("exclusive_write:enter") == 1
    finally:
        store.release_exit.set()
    with pytest.raises(asyncio.CancelledError):
        await first
    await second

    spans = _spans_never_overlap(store.events)
    assert len(spans) == 2
    assert "write_env" not in spans[0]
    assert spans[1][-1] == "write_env"
    assert world.log == ["write_env"]
    assert store.env_writes == [{"OTHER": "v"}]


class _WritersPastTheLockStore(LoggingStore):
    """A store counting the writers past the config-write lock at once.

    A writer asks for the store's span only once it holds the lock, so every writer between
    asking for the span and leaving it is past the lock. Each persist of the env signals
    ``persisting`` and then takes a while, so a second writer has time to arrive.
    """

    def __init__(self, log: list[str], **kwargs: Any) -> None:
        super().__init__(log, **kwargs)
        self._count_guard = threading.Lock()
        self._past_the_lock = 0
        self.most_past_the_lock = 0
        self.persisting = threading.Event()

    @contextmanager
    def exclusive_write(self) -> Iterator[None]:
        with self._count_guard:
            self._past_the_lock += 1
            self.most_past_the_lock = max(self.most_past_the_lock, self._past_the_lock)
        try:
            with super().exclusive_write():
                yield
        finally:
            with self._count_guard:
                self._past_the_lock -= 1

    def write_env(self, config: dict[str, str]) -> None:
        self.persisting.set()
        time.sleep(0.3)
        super().write_env(config)


async def test_two_writers_on_two_loops_in_two_threads_write_one_at_a_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """A serving-loop writer and a writer on a job's private loop: one holds the config-write
    lock at a time, and the other loop reads it as held while the first writes."""
    world = WriteLockWorld(monkeypatch)
    store = _WritersPastTheLockStore(world.log, manifest=m_server_manifest(), env={"M_PICK": "m__a", "M_GONE": "1"})
    world.store = store
    seen_held: list[bool] = []

    async def first() -> None:
        await world.service().apply_env_change({"FIRST": "v"})

    async def second() -> None:
        assert await asyncio.to_thread(store.persisting.wait, WAIT_TIMEOUT_S)
        seen_held.append(_write_lock_held())
        await world.service().apply_env_change({"SECOND": "v"})

    errors: list[BaseException] = []

    def on_a_loop_of_its_own(work: Callable[[], Awaitable[None]]) -> threading.Thread:
        async def run() -> None:
            await work()

        def target() -> None:
            try:
                asyncio.run(run())
            except BaseException as exc:
                errors.append(exc)

        thread = threading.Thread(target=target, name="test-own-loop")
        thread.start()
        return thread

    threads = [on_a_loop_of_its_own(first), on_a_loop_of_its_own(second)]
    for thread in threads:
        await poll_until(lambda thread=thread: not thread.is_alive())
    assert errors == []
    assert seen_held == [True]
    assert store.most_past_the_lock == 1
    assert world.log == ["write_env", "write_env"]
    assert store.env_writes == [{"FIRST": "v"}, {"SECOND": "v"}]
