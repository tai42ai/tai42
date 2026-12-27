"""Live verification: the kit's Redis result backend and broker transport carry real traffic.

An app on a real Redis as broker and result backend sends a task to an in-process worker
and reads its result. A second test runs the worker and the client through a TCP relay
the test controls, closes it while the worker waits on its blocking read, and shows that
celery's own reconnect loop (logged at ERROR) brings the worker back once Redis answers
again. Two more run the result consumer alone through the relay: a result written while
its pub/sub reconnects is still delivered, and a reconnect past its retry raises the
connection error. A result stored between a wait's read of the stored state and the moment its
subscription stands is delivered too. Through a relay that closes a new connection before its handshake is
answered, a result backend command and a broker channel's opening PING still succeed
under the seam's retry. Many calls that wait at once through the task door each get their own
task's result, and a wait keeps its answer when an earlier result object of its task is
freed under it.

An ``integration`` test on the live Redis broker ``TAI_TEST_CELERY_BROKER`` names; selected without it, it fails.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import threading
import time
import uuid
from collections.abc import Iterator
from typing import Any, cast
from urllib.parse import urlsplit

import pytest
import redis
from celery import _state, states
from celery.result import AsyncResult
from tai42_kit.clients.impl.redis import ReentrantPubSub

from tai42_backend_celery.core import inspection, task_door
from tai42_backend_celery.core.redis_seam import KitRedisBackend, KitRedisTransport
from tai42_backend_celery.core.settings import celery_settings

from ._live_redis_worker import _app_on, _DropsFirstHandshake, _live_marks, _Relay, _result

pytestmark = _live_marks()


class _Records(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.ERROR)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


def test_a_task_round_trips_over_the_kit_backend_and_transport(live_broker: str, monkeypatch, run_worker) -> None:
    app = _app_on(monkeypatch, live_broker)
    run_worker(app)

    assert _result(app, timeout=30) == 5

    assert isinstance(app.backend, KitRedisBackend)
    assert app.backend.client.connection_pool.connection_kwargs["retry"]._label == "CELERY_RESULT_BACKEND"
    with app.pool.acquire(block=True) as connection:
        assert isinstance(connection.transport, KitRedisTransport)
        pool_kwargs = connection.default_channel.client.connection_pool.connection_kwargs
        assert pool_kwargs["retry"]._label == "CELERY_BROKER_URL"


def test_a_redis_restart_under_a_waiting_worker_is_recovered_by_celerys_loop(
    live_broker: str, monkeypatch, run_worker
) -> None:
    upstream = urlsplit(live_broker)
    records = _Records()
    consumer_logger = logging.getLogger("celery.worker.consumer.consumer")
    consumer_logger.addHandler(records)
    with _Relay((upstream.hostname or "localhost", upstream.port or 6379)) as relay:
        relay.open()
        try:
            app = _app_on(monkeypatch, f"redis://127.0.0.1:{relay.port}{upstream.path or '/0'}")
            run_worker(app)
            assert _result(app, timeout=30) == 5

            # The worker now waits on its blocking read; the relay going away is a Redis restart.
            relay.close()
            deadline = time.monotonic() + 30
            while not any("Cannot connect" in message for message in records.messages):
                assert time.monotonic() < deadline, f"celery logged no reconnect error: {records.messages}"
                time.sleep(0.1)

            relay.open()
            assert _result(app, timeout=40) == 5
        finally:
            consumer_logger.removeHandler(records)
            relay.close()


def _open_door_on(app: Any, monkeypatch: pytest.MonkeyPatch, task_name: str) -> None:
    """Point the task door and the inspection at ``app``, the door sending ``task_name``."""
    # This process hosts the worker, which arms celery's guard against a wait inside a task.
    _state._set_task_join_will_block(False)
    monkeypatch.setenv("CELERY_QUEUE_NAME", app.conf.task_default_queue)
    celery_settings.cache_clear()
    monkeypatch.setattr(task_door, "celery_app", app)
    monkeypatch.setattr(inspection, "celery_app", app)
    monkeypatch.setattr(task_door, "tool_execution", app.tasks[task_name])


def test_many_waits_at_once_each_get_their_own_answer(live_broker: str, monkeypatch, run_worker) -> None:
    app = _app_on(monkeypatch, live_broker)
    run_worker(app)
    assert _result(app, timeout=30) == 5
    _open_door_on(app, monkeypatch, "tests.live_seam_add")
    door = task_door.CeleryTaskDoor()

    async def sync_call(n: int) -> int:
        return await door.wait(await door.submit((n, 0), {}, {}, None), 30)

    async def calls() -> list[list[int]]:
        return [await asyncio.gather(*(sync_call(n) for n in range(12))) for _ in range(3)]

    assert asyncio.run(calls()) == [list(range(12))] * 3


@pytest.mark.parametrize("wait", ["door", "inspection"])
def test_a_wait_keeps_its_answer_when_an_earlier_result_object_of_its_task_is_freed(
    live_broker: str, monkeypatch, run_worker, wait: str
) -> None:
    app = _app_on(monkeypatch, live_broker)
    run_worker(app)
    assert _result(app, timeout=30) == 5
    _open_door_on(app, monkeypatch, "tests.live_async_sleep")

    # A connect error's traceback keeps the frames that made a result object, and the object,
    # until the garbage collector runs, on whichever thread it runs.
    kept: list[Any] = []
    init = AsyncResult.__init__

    def kept_init(self: Any, *args: Any, **kwargs: Any) -> None:
        init(self, *args, **kwargs)
        kept.append(self)

    with monkeypatch.context() as patch:
        patch.setattr(AsyncResult, "__init__", kept_init)
        task_id = task_door.send_tool_execution((1.0,), {}, {"queue": app.conf.task_default_queue})
        inspection._state(task_id)
    assert len(kept) == 2
    freeing = threading.Timer(0.4, kept.clear)
    freeing.start()
    try:
        if wait == "door":
            assert task_door._await_result(task_id, 10) == 1.0
        else:
            assert inspection._read_result(task_id, 10) == (True, states.SUCCESS, 1.0)
    finally:
        freeing.join()


def _drop_fanout_links(url: str) -> int:
    """Kill every pattern-subscribed client on ``url`` (the worker's fanout LISTEN link); returns how many."""
    direct = redis.Redis.from_url(url)
    try:
        clients = cast("list[dict[str, Any]]", direct.client_list())
        listeners = [client for client in clients if int(client.get("psub", 0)) > 0]
        for client in listeners:
            direct.client_kill_filter(_id=client["id"])
        return len(listeners)
    finally:
        direct.close()


def test_a_worker_whose_fanout_link_drops_keeps_consuming_tasks(live_broker: str, monkeypatch, run_worker) -> None:
    # Only the LISTEN connection drops. kombu takes that socket off its event loop and
    # counts on the error reaching celery, whose consumer restart registers it again.
    app = _app_on(monkeypatch, live_broker)
    run_worker(app)
    assert _result(app, timeout=30) == 5

    assert _drop_fanout_links(live_broker) >= 1

    assert _result(app, timeout=30) == 5


def _drop_every_other_client(url: str) -> int:
    """Kill every client on ``url`` but the connection doing the killing; returns how many."""
    direct = redis.Redis.from_url(url)
    try:
        own = direct.client_id()
        clients = cast("list[dict[str, Any]]", direct.client_list())
        others = [client for client in clients if int(client["id"]) != own]
        for client in others:
            direct.client_kill_filter(_id=client["id"])
        return len(others)
    finally:
        direct.close()


def test_a_control_reply_read_that_drops_raises_and_the_next_call_reconnects(
    live_broker: str, monkeypatch, run_worker
) -> None:
    # A control reply read is polled by kombu, so the broker retry never reconnects it.
    app = _app_on(monkeypatch, live_broker)
    run_worker(app)
    assert _result(app, timeout=30) == 5
    inspect = app.control.inspect(timeout=5)
    assert inspect.ping()

    assert _drop_every_other_client(live_broker) >= 1

    with pytest.raises(redis.ConnectionError):
        inspect.ping()
    # The worker's own links dropped too; once its consumer restart serves a task, the next call reconnects.
    assert _result(app, timeout=30) == 5
    assert inspect.ping()


@contextlib.contextmanager
def _relayed_app(
    broker_url: str, monkeypatch: pytest.MonkeyPatch, *, result_retry_attempts: int
) -> Iterator[tuple[Any, _Relay]]:
    """A plugin app on the broker through a relay the test controls; closed at exit."""
    upstream = urlsplit(broker_url)
    with _Relay((upstream.hostname or "localhost", upstream.port or 6379)) as relay:
        relay.open()
        app = _app_on(
            monkeypatch,
            f"redis://127.0.0.1:{relay.port}{upstream.path or '/0'}",
            result_retry_attempts=result_retry_attempts,
        )
        try:
            yield app, relay
        finally:
            consumer = app.backend.result_consumer
            consumer.stop()
            # A result still held by a captured log record (its retried error's traceback
            # pins the wait) is collected after this test, and a collected result
            # unsubscribes on the consumer's pub/sub: with none left, it sends nothing,
            # instead of retrying against the closed relay inside a later test.
            consumer._pubsub = None
            app.backend.client.connection_pool.disconnect()
            app.close()
            relay.close()
            celery_settings.cache_clear()


def _wait_in_thread(result: Any) -> tuple[threading.Thread, dict[str, Any]]:
    """Wait on ``result`` in a daemon thread, so a wait that never returns fails the test instead of hanging it."""
    outcome: dict[str, Any] = {}

    def wait() -> None:
        try:
            outcome["value"] = result.get(timeout=30, disable_sync_subtasks=False)
        except Exception as exc:  # the test asserts on the error the wait raised
            outcome["error"] = exc

    thread = threading.Thread(target=wait, name="live-seam-waiter", daemon=True)
    thread.start()
    return thread, outcome


def _wait_subscribed(direct: Any, key: bytes) -> None:
    deadline = time.monotonic() + 10
    while not direct.pubsub_numsub(key)[0][1]:
        assert time.monotonic() < deadline, "the result consumer never subscribed"
        time.sleep(0.05)


def _wait_on_the_pubsub(direct: Any, result: Any) -> tuple[threading.Thread, dict[str, Any]]:
    """Wait on ``result`` in a daemon thread; return once that wait reads the result consumer's pub/sub.

    A wait subscribes its task, reads the task's stored state over a pooled connection,
    then reads the pub/sub. A link dropped after this returns drops under the pub/sub
    read, never under that stored-state read.
    """
    consumer = result.backend.result_consumer
    draining = threading.Event()
    drain_events = consumer.drain_events

    def signalled(timeout: float | None = None) -> None:
        draining.set()
        drain_events(timeout=timeout)

    consumer.drain_events = signalled
    try:
        waiter, outcome = _wait_in_thread(result)
        _wait_subscribed(direct, result.backend.get_key_for_task(result.id))
        assert draining.wait(10), "the wait never read the result consumer's pub/sub"
    finally:
        del consumer.drain_events
    return waiter, outcome


def test_a_result_written_while_the_consumer_reconnects_is_delivered(live_broker: str, monkeypatch) -> None:
    direct = redis.Redis.from_url(live_broker)
    with _relayed_app(live_broker, monkeypatch, result_retry_attempts=30) as (app, relay):
        task_id = uuid.uuid4().hex
        key = app.backend.get_key_for_task(task_id)
        waiter, outcome = _wait_on_the_pubsub(direct, app.AsyncResult(task_id))

        # The consumer's link drops; the task's result is written while it reconnects.
        relay.close()
        meta = {**app.backend._get_result_meta(5, states.SUCCESS, None, None), "task_id": task_id}
        direct.set(key, app.backend.encode(meta))
        relay.open()

        waiter.join(20)
        assert outcome == {"value": 5}
    direct.delete(key)
    direct.close()


def test_a_result_stored_before_the_waits_subscription_stands_is_delivered(live_broker: str, monkeypatch) -> None:
    direct = redis.Redis.from_url(live_broker)
    with _relayed_app(live_broker, monkeypatch, result_retry_attempts=0) as (app, _relay):
        task_id = uuid.uuid4().hex
        consumer = app.backend.result_consumer
        subscribe = ReentrantPubSub.subscribe
        read_stored = consumer.on_wait_for_pending
        on_the_way: list[Any] = []

        def late_subscribe(self: Any, *args: Any, **kwargs: Any) -> None:
            on_the_way.append(functools.partial(subscribe, self, *args, **kwargs))

        def store_right_after_the_read(result: Any, **kwargs: Any) -> None:
            # The wait has sent its subscribe and read no stored state; the task ends, then
            # the subscribe arrives.
            read_stored(result, **kwargs)
            _publish_result(direct, app, task_id, store=True)
            for arrive in on_the_way:
                arrive()

        monkeypatch.setattr(ReentrantPubSub, "subscribe", late_subscribe)
        monkeypatch.setattr(consumer, "on_wait_for_pending", store_right_after_the_read)

        result = app.AsyncResult(task_id)
        assert result.get(timeout=5, disable_sync_subtasks=False) == 5
        assert len(on_the_way) == 1
        direct.delete(app.backend.get_key_for_task(task_id))
    direct.close()


def test_a_reconnect_past_its_retry_raises_the_connection_error(live_broker: str, monkeypatch) -> None:
    direct = redis.Redis.from_url(live_broker)
    with _relayed_app(live_broker, monkeypatch, result_retry_attempts=2) as (app, relay):
        waiter, outcome = _wait_on_the_pubsub(direct, app.AsyncResult(uuid.uuid4().hex))

        relay.close()

        waiter.join(20)
        assert isinstance(outcome.get("error"), redis.ConnectionError), outcome
    direct.close()


def _publish_result(direct: Any, app: Any, task_id: str, *, store: bool) -> None:
    """Publish ``task_id``'s result as the backend does; ``store`` also writes its stored state."""
    meta = {**app.backend._get_result_meta(5, states.SUCCESS, None, None), "task_id": task_id}
    encoded = app.backend.encode(meta)
    if store:
        direct.set(app.backend.get_key_for_task(task_id), encoded)
    direct.publish(app.backend.get_key_for_task(task_id), encoded)


def _fail_a_wait(direct: Any, app: Any, relay: _Relay, task_id: str) -> Any:
    """Wait on ``task_id`` while the relay goes away; the wait's reconnect fails. Returns the awaited result."""
    result = app.AsyncResult(task_id)
    waiter, outcome = _wait_on_the_pubsub(direct, result)
    relay.close()
    waiter.join(20)
    assert isinstance(outcome.get("error"), redis.ConnectionError), outcome
    relay.open()
    return result


def test_a_wait_after_a_failed_reconnect_subscribes_its_already_pending_task(live_broker: str, monkeypatch) -> None:
    direct = redis.Redis.from_url(live_broker)
    with _relayed_app(live_broker, monkeypatch, result_retry_attempts=0) as (app, relay):
        task_id = uuid.uuid4().hex
        pending = _fail_a_wait(direct, app, relay, task_id)

        # A second wait on the same result: its task is already pending, so no new subscribe is sent for it.
        waiter, outcome = _wait_in_thread(pending)
        _wait_subscribed(direct, app.backend.get_key_for_task(task_id))
        _publish_result(direct, app, task_id, store=True)

        waiter.join(20)
        assert outcome == {"value": 5}
        direct.delete(app.backend.get_key_for_task(task_id))
    direct.close()


def test_a_new_wait_after_a_failed_reconnect_resubscribes_every_pending_task(live_broker: str, monkeypatch) -> None:
    direct = redis.Redis.from_url(live_broker)
    with _relayed_app(live_broker, monkeypatch, result_retry_attempts=0) as (app, relay):
        pending_id, new_id = uuid.uuid4().hex, uuid.uuid4().hex
        pending = _fail_a_wait(direct, app, relay, pending_id)

        waiter, outcome = _wait_in_thread(app.AsyncResult(new_id))
        _wait_subscribed(direct, app.backend.get_key_for_task(pending_id))
        # Published only: the pending task's result reaches it through the subscription alone.
        _publish_result(direct, app, pending_id, store=False)
        _publish_result(direct, app, new_id, store=True)

        waiter.join(20)
        assert outcome == {"value": 5}
        assert pending.get(timeout=5, disable_sync_subtasks=False) == 5
        direct.delete(app.backend.get_key_for_task(new_id))
    direct.close()


def test_a_wait_after_a_failed_reconnect_catches_up_a_result_stored_in_the_outage(
    live_broker: str, monkeypatch
) -> None:
    direct = redis.Redis.from_url(live_broker)
    with _relayed_app(live_broker, monkeypatch, result_retry_attempts=0) as (app, relay):
        pending_id, new_id = uuid.uuid4().hex, uuid.uuid4().hex
        pending = _fail_a_wait(direct, app, relay, pending_id)
        meta = {**app.backend._get_result_meta(5, states.SUCCESS, None, None), "task_id": pending_id}
        direct.set(app.backend.get_key_for_task(pending_id), app.backend.encode(meta))

        waiter, outcome = _wait_in_thread(app.AsyncResult(new_id))
        _publish_result(direct, app, new_id, store=True)
        waiter.join(20)

        assert outcome == {"value": 5}
        assert pending._cache is not None
        assert pending._cache["status"] == states.SUCCESS
        for task_id in (pending_id, new_id):
            direct.delete(app.backend.get_key_for_task(task_id))
    direct.close()


def test_a_pubsub_rebuilt_with_nothing_awaited_still_catches_up_after_a_drop(live_broker: str, monkeypatch) -> None:
    direct = redis.Redis.from_url(live_broker)
    with _relayed_app(live_broker, monkeypatch, result_retry_attempts=30) as (app, relay):
        consumer = app.backend.result_consumer
        # A connection error with no task awaited rebuilds the pub/sub with nothing to subscribe.
        with consumer.reconnect_on_error():
            raise redis.ConnectionError("link lost")
        assert consumer._pubsub is not None

        # A later wait subscribes on that pub/sub; its link drops and the result is stored meanwhile.
        task_id = uuid.uuid4().hex
        key = app.backend.get_key_for_task(task_id)
        waiter, outcome = _wait_on_the_pubsub(direct, app.AsyncResult(task_id))
        relay.close()
        meta = {**app.backend._get_result_meta(5, states.SUCCESS, None, None), "task_id": task_id}
        direct.set(key, app.backend.encode(meta))
        relay.open()

        waiter.join(20)
        assert outcome == {"value": 5}
    direct.delete(key)
    direct.close()


def test_a_catch_up_that_fails_after_the_reconnect_ends_the_wait_on_the_result_backend_budget(
    live_broker: str, monkeypatch, caplog
) -> None:
    budget = 3
    direct = redis.Redis.from_url(live_broker)
    with _relayed_app(live_broker, monkeypatch, result_retry_attempts=budget) as (app, relay):
        consumer = app.backend.result_consumer
        catch_up = consumer.catch_up
        catch_ups: list[None] = []

        def unreachable_catch_up() -> None:
            # Each catch-up finds the relay gone: its stored-state read spends the
            # result-backend budget and raises, then the relay comes back.
            catch_ups.append(None)
            relay.close()
            try:
                catch_up()
            finally:
                relay.open()

        waiter, outcome = _wait_on_the_pubsub(direct, app.AsyncResult(uuid.uuid4().hex))
        consumer.catch_up = unreachable_catch_up
        caplog.set_level(logging.WARNING, logger="tai42_kit.clients.impl.redis")
        relay.close()
        relay.open()

        waiter.join(20)
        assert isinstance(outcome.get("error"), redis.ConnectionError), outcome
        # Two catch-ups: the reconnect inside the read, then the pub/sub the consumer rebuilds.
        assert catch_ups == [None, None]
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        # Each catch-up's read logs one WARNING per retried attempt; the read's drop logs at most one.
        assert len(warnings) <= 2 * budget + 1, [r.getMessage() for r in warnings]
    direct.close()


@contextlib.contextmanager
def _handshake_dropping_relay(broker_url: str) -> Iterator[tuple[_DropsFirstHandshake, str]]:
    """A relay to the broker whose first connection drops before its handshake, and its URL; closed at exit."""
    upstream = urlsplit(broker_url)
    with _DropsFirstHandshake((upstream.hostname or "localhost", upstream.port or 6379)) as relay:
        relay.open()
        try:
            yield relay, f"redis://127.0.0.1:{relay.port}{upstream.path or '/0'}"
        finally:
            relay.close()
            celery_settings.cache_clear()


def test_a_result_backend_command_whose_new_connection_drops_in_its_handshake_is_retried(
    live_broker: str, monkeypatch
) -> None:
    with _handshake_dropping_relay(live_broker) as (relay, url):
        app = _app_on(monkeypatch, url, result_retry_attempts=30)
        try:
            assert app.backend.client.get(f"tai42-live-seam-absent-{uuid.uuid4().hex}") is None
        finally:
            app.backend.client.connection_pool.disconnect()
            app.close()
    assert relay.dropped_first == 1


def test_a_broker_channel_whose_new_connection_drops_in_its_handshake_opens(live_broker: str, monkeypatch) -> None:
    with _handshake_dropping_relay(live_broker) as (relay, url):
        app = _app_on(monkeypatch, url)
        connection = app.connection_for_write()
        transport = connection.transport
        try:
            # The channel's constructor PINGs on a new connection of its pool.
            channel = transport.create_channel(transport)
            channel.close()
        finally:
            connection.release()
            app.close()
    assert relay.dropped_first == 1
