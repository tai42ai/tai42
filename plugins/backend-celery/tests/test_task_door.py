"""The Celery task door: the task options as ``apply_async`` keywords, and the wait on a result."""

from __future__ import annotations

import asyncio
import contextvars
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from celery.backends.cache import CacheBackend
from celery.exceptions import TimeoutError as CeleryTimeoutError
from celery.exceptions import WorkerLostError
from tai42_contract.backend import CallbackSchema, TaskRunCutError, TaskWaitTimeoutError
from tai42_contract.interactions import (
    DeferredBinding,
    RunTerminalFailed,
    SuspendedInteraction,
    current_run_door,
    deferred_binding_scope,
)
from tai42_contract.secrets import SECRET_PLACEHOLDER
from tai42_contract.tools import RunDelivery, run_delivery
from tai42_kit.settings import reset_all_settings
from tai42_kit.utils.schedule_subject import WAITING_RUN_ARG

from tai42_backend_celery.core import inspection, task_door
from tai42_backend_celery.core.app import celery_app
from tai42_backend_celery.core.inspection import CeleryInspection
from tai42_backend_celery.core.job_json import read_job_json, write_job_json
from tai42_backend_celery.core.task_door import CeleryTaskDoor

from .conftest import ReleaseRecorder, stub_app_instance


class _FakeTask:
    """Records each send, with the thread it was made on and the result object it gave."""

    def __init__(self) -> None:
        self.backend = ReleaseRecorder()
        self.results: list[SimpleNamespace] = []
        self.calls: list[dict[str, Any]] = []
        self.threads: list[int] = []

    def apply_async(self, args: Any = None, kwargs: Any = None, **opts: Any) -> Any:
        self.threads.append(threading.get_ident())
        self.calls.append({"args": args, "kwargs": kwargs, "opts": opts})
        self.results.append(SimpleNamespace(id="task-123", backend=self.backend))
        return self.results[-1]


@pytest.fixture
def fake_task(monkeypatch: pytest.MonkeyPatch) -> _FakeTask:
    task = _FakeTask()
    monkeypatch.setattr(task_door, "tool_execution", task)
    return task


async def test_submit_sends_the_tool_kwargs_to_the_settings_queue(fake_task: _FakeTask, plain_tool: str) -> None:
    kwargs = {"backend_tool_name": plain_tool, "x": 1}

    handle = await CeleryTaskDoor().submit(("a",), kwargs, {}, None)

    assert handle == "task-123"
    assert fake_task.calls == [
        {"args": ("a",), "kwargs": kwargs, "opts": {"queue": "celery", "kwargsrepr": str(kwargs)}}
    ]


async def test_a_sent_task_s_result_object_is_released_on_the_sending_thread(fake_task: _FakeTask) -> None:
    await CeleryTaskDoor().submit((), {}, {}, None)

    assert fake_task.backend.released == [("task-123", fake_task.threads[0])]
    assert [result.backend for result in fake_task.results] == [None]


async def test_a_queue_label_sends_to_the_derived_queue(fake_task: _FakeTask) -> None:
    await CeleryTaskDoor().submit((), {}, {"queue": "q1", "priority": 3}, None)

    [call] = fake_task.calls
    assert call["opts"] == {"queue": "celery.q1", "priority": 3, "kwargsrepr": "{}"}


def test_the_offered_options_leave_where_a_task_goes_to_the_queue_label() -> None:
    assert set(CeleryTaskDoor().task_opts) == {"priority", "retry"}


async def test_the_loop_goes_on_during_a_send_that_stalls(monkeypatch: pytest.MonkeyPatch) -> None:
    released = threading.Event()

    class _StalledTask(_FakeTask):
        def apply_async(self, args: Any = None, kwargs: Any = None, **opts: Any) -> Any:
            assert released.wait(5), "the loop stood still for the whole send"
            return super().apply_async(args=args, kwargs=kwargs, **opts)

    task = _StalledTask()
    monkeypatch.setattr(task_door, "tool_execution", task)
    asyncio.get_running_loop().call_soon(released.set)

    assert await CeleryTaskDoor().submit((), {}, {}, None) == "task-123"

    assert task.threads != [threading.get_ident()]


async def test_a_send_leaves_at_once_while_waits_hold_every_thread_they_may(
    fake_task: _FakeTask, monkeypatch: pytest.MonkeyPatch
) -> None:
    ended = threading.Event()

    class _HeldResults(_FakeResults):
        def __call__(self, task_id: str, app: Any = None) -> Any:
            result = super().__call__(task_id, app)
            result.get = lambda timeout=None: ended.wait(timeout)
            result.ready = lambda: False
            return result

    monkeypatch.setattr(task_door, "AsyncResult", _HeldResults())
    monkeypatch.setattr(inspection, "AsyncResult", _HeldResults())
    asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=1))
    door = CeleryTaskDoor()
    waits = [
        asyncio.create_task(door.wait("task-1", 5)),
        asyncio.create_task(CeleryInspection("celery").task_result("task-2", 5)),
    ]
    try:
        await asyncio.sleep(0)
        assert await asyncio.wait_for(door.submit((), {}, {}, None), 2) == "task-123"
        assert not any(wait.done() for wait in waits)
    finally:
        ended.set()
        await asyncio.gather(*waits)


async def test_the_queue_derives_from_the_queue_name_setting(
    fake_task: _FakeTask, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CELERY_QUEUE_NAME", "stack-1")
    reset_all_settings()
    try:
        await CeleryTaskDoor().submit((), {}, {"queue": "gpu"}, None)
    finally:
        reset_all_settings()

    [call] = fake_task.calls
    assert call["opts"]["queue"] == "stack-1.gpu"


async def test_a_label_outside_the_grammar_sends_nothing(fake_task: _FakeTask) -> None:
    with pytest.raises(ValueError, match=r"must match \[A-Za-z0-9_-\]\+"):
        await CeleryTaskDoor().submit((), {}, {"queue": "a.b"}, None)

    assert fake_task.calls == []


async def test_a_callback_becomes_a_link_running_the_callback_task(fake_task: _FakeTask) -> None:
    callback = CallbackSchema(tool="follow_up")

    await CeleryTaskDoor().submit((), {}, {}, callback)

    [call] = fake_task.calls
    assert call["opts"]["link"].task == task_door.callback_task.name
    assert call["opts"]["link"].args == (callback,)


async def test_a_callback_runs_on_the_task_s_own_derived_queue(fake_task: _FakeTask) -> None:
    await CeleryTaskDoor().submit((), {}, {"queue": "gpu"}, CallbackSchema(tool="follow_up"))

    [call] = fake_task.calls
    assert call["opts"]["queue"] == "celery.gpu"
    assert call["opts"]["link"].options["queue"] == "celery.gpu"


async def test_a_callback_without_a_label_runs_on_the_settings_queue(fake_task: _FakeTask) -> None:
    await CeleryTaskDoor().submit((), {}, {}, CallbackSchema(tool="follow_up"))

    [call] = fake_task.calls
    assert call["opts"]["link"].options["queue"] == "celery"


class _FakeResults:
    """Stand-in for celery's ``AsyncResult`` class: each result it makes records the thread it was made and read on."""

    def __init__(self, value: Any = None, exc: Exception | None = None) -> None:
        self._value = value
        self._exc = exc
        self.backend = ReleaseRecorder()
        self.made: list[SimpleNamespace] = []

    def __call__(self, task_id: str, app: Any = None) -> Any:
        assert app is celery_app
        result = SimpleNamespace(
            id=task_id, status="STARTED", backend=self.backend, made_on=threading.get_ident(), gets=[]
        )

        def get(timeout: float | None = None) -> Any:
            result.gets.append((timeout, threading.get_ident()))
            if self._exc is not None:
                raise self._exc
            return self._value

        result.get = get
        self.made.append(result)
        return result


async def test_wait_returns_the_result_within_the_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    results = _FakeResults(value="worker-result")
    monkeypatch.setattr(task_door, "AsyncResult", results)

    assert await CeleryTaskDoor().wait("task-123", 7) == "worker-result"

    [result] = results.made
    assert result.id == "task-123"
    assert [timeout for timeout, _thread in result.gets] == [7]


async def test_the_handle_is_not_shared_across_threads(fake_task: _FakeTask, monkeypatch: pytest.MonkeyPatch) -> None:
    """The handle is the task's id alone: a result object, which reads one connection, stays on its wait's thread."""
    results = _FakeResults(value="done")
    monkeypatch.setattr(task_door, "AsyncResult", results)
    door = CeleryTaskDoor()

    handle = await door.submit((), {}, {}, None)
    assert handle == door.task_id(handle) == "task-123"
    assert await asyncio.gather(*(door.wait(handle, 5) for _ in range(4))) == ["done"] * 4

    assert len(results.made) == 4
    for result in results.made:
        assert result.made_on != threading.get_ident()
        assert result.gets == [(5, result.made_on)]
    assert sorted(results.backend.released) == sorted(("task-123", result.made_on) for result in results.made)


async def test_a_failed_wait_leaves_nothing_to_release_on_another_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    results = _FakeResults(exc=ValueError("boom"))
    monkeypatch.setattr(task_door, "AsyncResult", results)

    with pytest.raises(ValueError, match="boom"):
        await CeleryTaskDoor().wait("task-123", 5)

    [result] = results.made
    assert results.backend.released == [("task-123", result.made_on)]
    assert result.backend is None


async def test_wait_running_out_raises_the_wait_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(task_door, "AsyncResult", _FakeResults(exc=CeleryTimeoutError("timed out")))

    with pytest.raises(TaskWaitTimeoutError, match=r"^task task-123 still STARTED after 5 seconds$") as raised:
        await CeleryTaskDoor().wait("task-123", 5)
    assert isinstance(raised.value.__cause__, CeleryTimeoutError)


async def test_wait_raises_the_tasks_own_exception(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(task_door, "AsyncResult", _FakeResults(exc=ValueError("boom")))
    with pytest.raises(ValueError, match="boom"):
        await CeleryTaskDoor().wait("task-123", 5)


@pytest.mark.usefixtures("stored_results")
async def test_a_task_whose_worker_died_inside_it_is_told_as_a_cut_run(result_backend: CacheBackend) -> None:
    result_backend.mark_as_failure("lost", WorkerLostError("Worker exited prematurely: signal 9 (SIGKILL) Job: 0."))

    with pytest.raises(TaskRunCutError, match=r"^task lost: Worker exited prematurely: signal 9 ") as raised:
        await CeleryTaskDoor().wait("lost", 5)
    assert isinstance(raised.value.__cause__, WorkerLostError)


async def test_wait_raises_a_failed_run_with_its_outcome_and_its_reply(failed_run_task: str) -> None:
    with pytest.raises(RunTerminalFailed) as raised:
        await CeleryTaskDoor().wait(failed_run_task, 5)

    assert raised.value.outcome == {"status": "error", "code": 7}
    assert raised.value.reply == "Try again tomorrow."
    assert raised.value.run_delivery_id == "run-1"


class _SentMessages:
    """Records the task messages Celery sends, in place of the broker."""

    def __init__(self) -> None:
        self.messages: list[Any] = []

    def send(self, producer: Any, name: str, message: Any, **options: Any) -> None:
        self.messages.append(message)


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> _SentMessages:
    recorder = _SentMessages()
    monkeypatch.setattr(celery_app, "producer_or_acquire", lambda producer=None: nullcontext(MagicMock()))
    monkeypatch.setattr(celery_app.amqp, "send_task_message", recorder.send)
    # Each thread has a backend object of its own.
    monkeypatch.setattr(type(celery_app.backend), "on_task_call", lambda self, producer, task_id: None)
    return recorder


def sample_tool(text: str) -> str:
    """Echo ``text``."""
    return text


async def test_an_expires_given_as_text_seconds_sends_an_expiry_that_many_seconds_away(sent: _SentMessages) -> None:
    _kind, async_task = stub_app_instance.extensions.registered["async_task"]
    before = datetime.now(UTC)

    await async_task(sample_tool, "sample_tool", "doc")(text="hi", expires="90")

    [message] = sent.messages
    expiry = datetime.fromisoformat(message.headers["expires"])
    assert timedelta(seconds=89) <= expiry - before <= timedelta(seconds=91)


@pytest.fixture
def worker_in_process(sent: _SentMessages, stored_results: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """Each task sent runs at once in this process, its message written and read as the queue carries it."""

    def run(producer: Any, name: str, message: Any, **options: Any) -> None:
        args, kwargs, _embed = read_job_json(write_job_json(message.body))
        # The worker shares nothing with the sender but the message.
        contextvars.Context().run(task_door.tool_execution.apply, args, kwargs, task_id=message.headers["id"])

    monkeypatch.setattr(celery_app.amqp, "send_task_message", run)


@pytest.mark.usefixtures("worker_in_process")
async def test_a_waited_task_that_asks_runs_under_the_waiting_run_and_hands_it_the_pause(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pause = SuspendedInteraction(interaction_id="i-1", interaction_ids=["i-1"])
    doors: list[Any] = []

    async def asks(key: str, arguments: dict[str, Any]) -> SuspendedInteraction:
        doors.append(current_run_door())
        return pause

    monkeypatch.setattr(stub_app_instance.tools, "reply", asks)
    _kind, sync_task = stub_app_instance.extensions.registered["sync_task"]

    with run_delivery(RunDelivery("run-1", None)):
        waited = await sync_task(sample_tool, "sample_tool", "doc")(text="hi")

    assert waited == pause
    assert [door and door.run_delivery_id for door in doors] == ["run-1"]


async def test_a_message_shows_the_placeholder_for_the_input_of_the_run_that_waits(
    sent: _SentMessages, plain_tool: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    binding = DeferredBinding(attaches=[], run_input={"value": "s3cr3t"}, door_id="line", run_delivery_id="run-1")
    monkeypatch.setattr(task_door, "AsyncResult", _FakeResults(value="done"))
    _kind, sync_task = stub_app_instance.extensions.registered["sync_task"]

    with run_delivery(RunDelivery("run-1", None)), deferred_binding_scope(binding):
        await sync_task(sample_tool, plain_tool, "doc")(text="hi")

    [message] = sent.messages
    assert "s3cr3t" in str(message.body[1])
    assert f"'{WAITING_RUN_ARG}': '{SECRET_PLACEHOLDER}'" in message.headers["kwargsrepr"]


async def test_a_message_shows_the_placeholder_for_a_secret_argument_and_carries_its_value(
    sent: _SentMessages, secret_tool: str
) -> None:
    kwargs = {"backend_tool_name": secret_tool, "n": "job", "value": "s3cr3t"}

    await CeleryTaskDoor().submit((), kwargs, {}, None)

    [message] = sent.messages
    assert message.headers["kwargsrepr"] == "{'backend_tool_name': 'keep_secret', 'n': 'job', 'value': '[secret]'}"
    assert message.body[1] == kwargs == {"backend_tool_name": secret_tool, "n": "job", "value": "s3cr3t"}
