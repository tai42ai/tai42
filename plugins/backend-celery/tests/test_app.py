"""The Celery application factory wires RedBeat, pool restarts, and task events."""

from __future__ import annotations

import os
from collections.abc import Iterator
from typing import Any

import pytest
from celery.backends.cache import CacheBackend
from kombu.exceptions import DecodeError
from kombu.serialization import dumps, loads
from pydantic import BaseModel
from redbeat.schedulers import get_redis
from tai42_contract.interactions import ResumeBuffered, ResumeHandedOff, RunEnd, SuspendedInteraction
from tai42_contract.template import TemplatedText
from tai42_kit.backend import CallbackSchema
from tai42_kit.clients.impl.redis import _LoggedSyncRetry
from tai42_kit.settings import reset_all_settings

import tai42_backend_celery.core.app as app_module
from tai42_backend_celery.core.settings import celery_settings


def test_create_celery_app_wires_redbeat_and_events() -> None:
    conf: Any = app_module.celery_app.conf
    assert conf["beat_scheduler"] == "tai42_backend_celery.core.beat_scheduler.ProgressReportingScheduler"
    assert conf["redbeat_key_prefix"] == "redbeat:"
    assert conf["timezone"] == "UTC"
    assert conf["worker_pool_restarts"] is True
    assert conf["worker_send_task_events"] is True
    assert conf["task_send_sent_event"] is True
    assert conf["beat_max_loop_interval"] == celery_settings().beat_max_loop_interval
    # The dispatch job budget bounds every task the worker runs, dispatched or beat-fired.
    assert conf["task_time_limit"] == celery_settings().task_timeout


def test_create_celery_app_namespaces_redbeat_from_settings(monkeypatch) -> None:
    """The RedBeat schedule store's key prefix comes from the setting, so the
    harness can namespace each stack's beat store on a shared logical DB — a
    leaked beat on a re-leased DB cannot then fire this stack's schedules."""
    from tai42_backend_celery.core.settings import CelerySettings

    monkeypatch.setattr(
        app_module,
        "celery_settings",
        lambda: CelerySettings(redbeat_key_prefix="tai42_e2e_abc123:redbeat:"),
    )
    app = app_module.create_celery_app()
    assert app.conf["redbeat_key_prefix"] == "tai42_e2e_abc123:redbeat:"


def test_the_default_queue_is_the_queue_name_setting(monkeypatch) -> None:
    """A task sent without a queue (a RedBeat fire) lands on the settings queue the unlabelled worker consumes."""
    from tai42_backend_celery.core.settings import CelerySettings

    monkeypatch.setattr(app_module, "celery_settings", lambda: CelerySettings(queue_name="stack-1"))
    app = app_module.create_celery_app()
    assert app.conf["task_default_queue"] == "stack-1"


def test_the_job_budget_follows_the_dispatch_setting(monkeypatch) -> None:
    from tai42_backend_celery.core.settings import CelerySettings

    monkeypatch.setattr(app_module, "celery_settings", lambda: CelerySettings(task_timeout=77))
    assert app_module.create_celery_app().conf["task_time_limit"] == 77


# --- the RedBeat store's connection ---------------------------------------------


@pytest.fixture
def redbeat_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for key in list(os.environ):
        if key.startswith(("CELERY_", "TAI_DEFAULT_")):
            monkeypatch.delenv(key, raising=False)
    reset_all_settings()
    yield
    reset_all_settings()


@pytest.mark.usefixtures("redbeat_env")
def test_redbeat_connects_with_the_kit_connection_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CELERY_REDBEAT_REDIS_URL", "redis://beat.example:6390/5")
    monkeypatch.setenv("CELERY_REDBEAT_RETRY_ATTEMPTS", "2")
    monkeypatch.setenv("CELERY_REDBEAT_SOCKET_TIMEOUT", "3")
    monkeypatch.setenv("CELERY_REDBEAT_REDIS_MAX_CONNECTIONS", "7")

    app = app_module.create_celery_app()

    options = app.conf.redbeat_redis_options
    assert "url" not in options
    assert options["decode_responses"] is True
    assert options["socket_timeout"] == 3
    assert options["max_connections"] == 7
    assert isinstance(options["retry"], _LoggedSyncRetry)
    assert options["retry"]._budget == 2
    assert options["retry"]._label == "CELERY_REDBEAT_REDIS_URL"

    client = get_redis(app)
    connection_kwargs = client.connection_pool.connection_kwargs
    assert (connection_kwargs["host"], connection_kwargs["port"], connection_kwargs["db"]) == ("beat.example", 6390, 5)
    assert connection_kwargs["retry"] is options["retry"]
    assert connection_kwargs["decode_responses"] is True


@pytest.mark.usefixtures("redbeat_env")
def test_a_redis_app_builds_without_the_base_redis_namespace(monkeypatch: pytest.MonkeyPatch) -> None:
    """The broker and result backend bring their own URL, so no base Redis URL is required."""
    monkeypatch.setenv("CELERY_BROKER_URL", "redis://broker.example:6390/1")
    monkeypatch.setenv("CELERY_RESULT_BACKEND", "redis://results.example:6390/2")
    monkeypatch.delenv("REDIS_URL", raising=False)

    app = app_module.create_celery_app()

    assert app.backend.client.connection_pool.connection_kwargs["host"] == "results.example"
    connection = app.connection_for_write()
    channel = object.__new__(connection.transport.Channel)
    channel.connection = connection.transport
    assert channel._connparams()["host"] == "broker.example"


# The process's signals the host owns, every one Celery's stock worker application handles.
_HOST_SIGNALS = ("SIGTERM", "SIGINT", "SIGQUIT", "SIGHUP", "SIGUSR1", "SIGUSR2")


@pytest.fixture
def host_signal_handlers() -> Iterator[dict[str, Any]]:
    """The handlers of the host's signals as the test starts, put back after it."""
    import signal

    before = {name: signal.getsignal(getattr(signal, name)) for name in _HOST_SIGNALS}
    yield before
    for name, handler in before.items():
        signal.signal(getattr(signal, name), handler)


def test_the_app_s_worker_application_is_the_hosted_worker() -> None:
    assert issubclass(app_module.celery_app.Worker, app_module.HostedWorker)
    assert app_module.celery_app.Worker.app is app_module.celery_app


@pytest.fixture
def join_block_restored() -> Iterator[None]:
    """Celery's process-wide "a task join would block" flag as the test starts, put back after it.

    Building a real ``Worker`` sets the flag for the whole process; left set, a later
    ``AsyncResult.get`` in another test refuses with "Never call result.get() within a task!".
    """
    from celery._state import _set_task_join_will_block, task_join_will_block

    before = task_join_will_block()
    yield
    _set_task_join_will_block(before)


@pytest.mark.usefixtures("join_block_restored")
def test_the_hosted_worker_s_platform_tweaks_leave_the_process_s_signals_to_the_host(
    host_signal_handlers: dict[str, Any],
) -> None:
    import signal

    worker = app_module.celery_app.Worker(pool_cls="solo", quiet=True, redirect_stdouts=False, hostname="w@test")
    # Detached from a terminal: the case in which Celery's own worker also installs its SIGHUP restart.
    worker._isatty = False

    worker.install_platform_tweaks(worker)

    assert {name: signal.getsignal(getattr(signal, name)) for name in _HOST_SIGNALS} == host_signal_handlers


# --- what crosses the queue -------------------------------------------------------


def _over_the_wire(message: Any) -> Any:
    """``message`` encoded by the app's task serializer and decoded as a worker decodes it."""
    content_type, encoding, body = dumps(message, serializer=app_module.celery_app.conf.task_serializer)
    return loads(body, content_type, encoding, accept=app_module.celery_app.conf.accept_content)


# Tool data that names a class, or poses as what the serializer writes around a message.
_TOOL_DATA = [
    {"__module_path__": "no_such_module.Thing"},
    {"__module_path__": "tai42_contract.interactions.models.response.ResumeBuffered", "remaining_ids": ["i-1"]},
    {"__type__": "datetime", "__value__": "2026-02-01T00:00:00"},
    {"message": {"a": 1}, "typed": [[[], "ResumeHandedOff"]]},
    [{"deep": [{"__module_path__": "no_such_module.Thing"}]}],
]


@pytest.mark.parametrize("data", _TOOL_DATA)
def test_a_tool_s_argument_reaches_the_worker_as_the_data_it_is(data: Any) -> None:
    message = [[], {"backend_tool_name": "keep", "doc": data}, {"callbacks": None}]
    assert _over_the_wire(message) == message


@pytest.mark.parametrize("data", _TOOL_DATA)
def test_a_tool_s_result_is_read_back_as_the_data_it_is(result_backend: CacheBackend, data: Any) -> None:
    result_backend.store_result("t1", data, "SUCCESS")
    assert result_backend.get_result("t1") == data


@pytest.mark.parametrize(
    "end",
    [
        SuspendedInteraction(interaction_id="i-1", interaction_ids=["i-1", "i-2"], caller_interaction_ids=["i-2"]),
        ResumeBuffered(remaining_ids=["i-3"], resume_owner="assistant_resume"),
        ResumeHandedOff(),
        RunEnd(run_delivery_id="run-1", result={"answer": 42}),
    ],
)
def test_a_run_s_typed_end_is_read_back_as_itself(result_backend: CacheBackend, end: BaseModel) -> None:
    result_backend.store_result("t1", end, "SUCCESS")
    assert result_backend.get_result("t1") == end
    # A linked callback is sent the end as its first argument.
    [args, *_rest] = _over_the_wire([[end], {}, {}])
    assert args == [end]


def test_a_callback_crosses_as_the_mapping_of_its_fields() -> None:
    callback = CallbackSchema(tool="follow_up", condition=TemplatedText(content=".ok"))
    [[crossed], *_rest] = _over_the_wire([[callback], {}, {}])
    assert CallbackSchema.model_validate(crossed) == callback


def test_a_message_naming_a_type_no_job_carries_is_not_read() -> None:
    content_type, encoding, body = dumps(ResumeHandedOff(), serializer=app_module.celery_app.conf.task_serializer)
    with pytest.raises(DecodeError, match="Thing"):
        loads(str(body).replace("ResumeHandedOff", "Thing"), content_type, encoding)
