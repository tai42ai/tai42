"""Tests for the skeleton-owned monitoring impl: the no-op default conforms to
the contract protocols, and the registry installs/returns backends correctly.
"""

from __future__ import annotations

import contextvars
import logging
import threading
from unittest.mock import MagicMock

import pytest
from tai42_contract.monitoring import (
    Monitoring,
    MonitoringReader,
    MonitoringWriter,
    Span,
    TraceNotFoundError,
)
from tai42_kit.time_testing import WAIT_TIMEOUT_S, poll_until_blocking

from tai42_skeleton.monitoring import (
    NoOpMonitoring,
    NoOpReader,
    NoOpSpan,
    NoOpWriter,
    get_monitoring,
    init_monitoring,
    registry,
    reset_monitoring,
)

# --- conformance: the no-op default satisfies the contract protocols ---------


pytestmark = pytest.mark.usefixtures("monitoring_registry_cleared")


def test_noop_monitoring_conforms_to_contract_protocol():
    monitoring = NoOpMonitoring()
    assert isinstance(monitoring, Monitoring)


def test_noop_writer_conforms_to_contract_protocol():
    assert isinstance(NoOpWriter(), MonitoringWriter)


def test_noop_reader_conforms_to_contract_protocol():
    assert isinstance(NoOpReader(), MonitoringReader)


def test_noop_span_conforms_to_contract_protocol():
    assert isinstance(NoOpSpan(), Span)


def test_noop_monitoring_exposes_writer_and_reader_faces():
    monitoring = NoOpMonitoring()
    assert isinstance(monitoring.writer, MonitoringWriter)
    assert isinstance(monitoring.reader, MonitoringReader)


# --- registry behavior -------------------------------------------------------


def test_default_backend_is_the_noop():
    assert isinstance(get_monitoring(), NoOpMonitoring)


def test_default_backend_is_shared_across_calls():
    assert get_monitoring() is get_monitoring()


def test_register_a_backend_and_registry_returns_it():
    backend = NoOpMonitoring()
    init_monitoring(backend)
    assert get_monitoring() is backend


def test_reregister_shuts_down_replaced_backend_writer():
    # Outside a build, installing a new backend shuts down the previously-installed one's
    # writer, so its background flush thread / vendor client is not leaked when it is replaced.
    first = MagicMock()
    second = MagicMock()
    init_monitoring(first)
    init_monitoring(second)

    first.writer.shutdown.assert_called_once_with()
    second.writer.shutdown.assert_not_called()
    assert get_monitoring() is second


def test_a_reload_leaves_the_replaced_backend_running_and_hands_it_over():
    first = MagicMock()
    second = MagicMock()
    init_monitoring(first)
    registry.begin_staging()
    init_monitoring(second)
    registry.commit_staging()

    first.writer.shutdown.assert_not_called()
    assert get_monitoring() is second
    assert registry.take_replaced_backends() == [first]
    assert registry.take_replaced_backends() == []


def _reload_with(backend: Monitoring) -> None:
    registry.begin_staging()
    init_monitoring(backend)
    registry.commit_staging()


def _hold_in(run: contextvars.Context) -> registry.BackendHold:
    return run.run(registry.hold_backend_for_run)


def test_a_run_keeps_the_backend_it_started_on_until_it_ends():
    first, second, third = MagicMock(), MagicMock(), MagicMock()
    init_monitoring(first)
    run, later_run = contextvars.Context(), contextvars.Context()
    hold = _hold_in(run)
    _reload_with(second)
    later_hold = _hold_in(later_run)
    registry.shut_down_backends(registry.take_replaced_backends())

    assert run.run(get_monitoring) is first
    assert later_run.run(get_monitoring) is second
    assert get_monitoring() is second

    _reload_with(third)
    registry.shut_down_backends(registry.take_replaced_backends())
    assert run.run(get_monitoring) is first
    assert later_run.run(get_monitoring) is second
    first.writer.shutdown.assert_not_called()

    hold.release()
    poll_until_blocking(lambda: first.writer.shutdown.called)
    second.writer.shutdown.assert_not_called()
    assert run.run(get_monitoring) is third
    later_hold.release()
    poll_until_blocking(lambda: second.writer.shutdown.called)


def test_a_replaced_backend_waits_for_every_run_that_holds_it():
    first = MagicMock()
    init_monitoring(first)
    outer = contextvars.Context()
    holds = [_hold_in(outer), _hold_in(outer), _hold_in(contextvars.Context())]
    _reload_with(NoOpMonitoring())
    for hold in holds[:2]:
        hold.release()
        hold.release()
    registry.shut_down_backends(registry.take_replaced_backends())
    first.writer.shutdown.assert_not_called()
    holds[2].release()
    poll_until_blocking(lambda: first.writer.shutdown.called)
    first.writer.shutdown.assert_called_once_with()


def test_a_run_that_started_with_no_backend_registered_stays_on_the_noop_over_a_reload():
    run = contextvars.Context()
    _hold_in(run)
    backend = MagicMock()
    _reload_with(backend)
    assert isinstance(run.run(get_monitoring), NoOpMonitoring)
    assert get_monitoring() is backend


def test_a_retire_shuts_down_no_later_life_of_the_noop():
    backend = MagicMock()
    _reload_with(backend)
    [first_life] = registry.take_replaced_backends()
    _reload_with(first_life)
    run = contextvars.Context()
    _hold_in(run)
    _reload_with(MagicMock())
    registry.shut_down_backends([first_life])
    assert run.run(get_monitoring) is first_life


def test_the_replaced_backends_a_run_still_holds_are_flushed_as_the_process_stops():
    held, free = MagicMock(), MagicMock()
    init_monitoring(held)
    _hold_in(contextvars.Context())
    _reload_with(free)
    _reload_with(NoOpMonitoring())
    registry.shut_down_backends(registry.take_replaced_backends())
    registry.flush_replaced_backends()
    held.writer.flush.assert_called_once_with()
    free.writer.flush.assert_not_called()


def test_replaced_backends_are_shut_down_off_the_calling_thread_and_a_failure_is_logged(
    caplog: pytest.LogCaptureFixture,
):
    done = threading.Event()
    threads: list[threading.Thread] = []
    failing = MagicMock()
    failing.writer.shutdown.side_effect = RuntimeError("collector gone")
    replaced = MagicMock()

    def shutdown() -> None:
        threads.append(threading.current_thread())
        done.set()

    replaced.writer.shutdown.side_effect = shutdown
    init_monitoring(failing)
    _reload_with(replaced)
    _reload_with(NoOpMonitoring())
    with caplog.at_level(logging.ERROR):
        registry.shut_down_backends(registry.take_replaced_backends())
        assert done.wait(WAIT_TIMEOUT_S)
        poll_until_blocking(lambda: all(thread.name != "tai42-monitoring-shutdown" for thread in threading.enumerate()))

    assert threads[0] is not threading.current_thread()
    assert threads[0].daemon
    [record] = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert record.exc_info is not None
    assert str(record.exc_info[1]) == "collector gone"


def test_reset_falls_back_to_a_fresh_noop_default():
    custom = NoOpMonitoring()
    init_monitoring(custom)
    assert get_monitoring() is custom

    reset_monitoring()
    fallback = get_monitoring()
    assert isinstance(fallback, NoOpMonitoring)
    assert fallback is not custom


# --- the no-op reader raises (does not silently return) on a missing trace ----


async def test_noop_reader_get_trace_raises_trace_not_found():
    with pytest.raises(TraceNotFoundError):
        await NoOpReader().get_trace("does-not-exist")
