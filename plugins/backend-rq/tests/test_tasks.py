"""The job functions and the enqueue option mapping."""

from __future__ import annotations

from typing import Any

import fakeredis
import pytest
from rq.job import JobStatus
from tai42_contract.interactions import SuspendedInteraction
from tai42_kit.backend import CallbackSchema
from tai42_kit.clients.testing import client_ctx_yielding
from tai42_kit.utils.schedule_subject import (
    FORWARDED_STATE_CONTEXT_ARG,
    SCHEDULE_RUNS_AS_ARG,
    SCHEDULE_RUNS_AS_FINGERPRINT_ARG,
)

from tai42_backend_rq import tasks
from tai42_backend_rq.settings import rq_settings

from .conftest import failed_job, finished_job, finished_job_result_gone, job_in, perform_tool_job

_CONTEXT = {
    "door": "api",
    "candidates": {"target_kind": "tool", "target_name": "assistant", "by_kind": {"person": "p-1"}},
    "thread": None,
}
_FORWARDED = {
    FORWARDED_STATE_CONTEXT_ARG: _CONTEXT,
    SCHEDULE_RUNS_AS_ARG: "svc",
    SCHEDULE_RUNS_AS_FINGERPRINT_ARG: "fp-1",
}


# --- tool_execution ----------------------------------------------------------


def test_tool_execution_dispatches_the_tool(app):
    app.tools.run_result = {"out": 1}

    arg_name = rq_settings().tool_name_arg
    result = perform_tool_job(**{arg_name: "my_tool", "x": 5})

    assert result == {"out": 1}
    assert app.tools.run_calls == [("my_tool", {"x": 5})]


def test_enqueue_serializer_refuses_secret_value_payload():
    """RQ writes a job through its default (pickle) serializer; a ``SecretValue``
    in the job args must raise loudly there, never pickle the real value into
    the result/job store. The message carries no secret text."""
    from rq.serializers import resolve_serializer
    from tai42_contract.secrets import SecretValue

    serializer = resolve_serializer(None)
    with pytest.raises(TypeError) as excinfo:
        serializer.dumps({"args": (SecretValue("tok-4242-xyzzy"),), "kwargs": {}})
    assert "tok-4242-xyzzy" not in str(excinfo.value)


def test_tool_execution_raises_the_tool_s_error(app):
    app.tools.run_error = RuntimeError("tool blew up")

    arg_name = rq_settings().tool_name_arg
    with pytest.raises(RuntimeError, match="tool blew up"):
        perform_tool_job(**{arg_name: "my_tool"})


def test_tool_execution_called_with_no_job_current_raises(app):
    arg_name = rq_settings().tool_name_arg
    with pytest.raises(RuntimeError, match="no job is current"):
        tasks.tool_execution(**{arg_name: "my_tool"}).close()
    assert app.tools.run_calls == []


# --- callback_job ------------------------------------------------------------


@pytest.fixture
def conn(monkeypatch: pytest.MonkeyPatch) -> fakeredis.FakeRedis:
    """The Redis the callback job leases, holding the primary jobs the tests put there."""
    redis = fakeredis.FakeRedis(server=fakeredis.FakeServer())
    monkeypatch.setattr(tasks, "client_ctx", client_ctx_yielding(redis))
    return redis


def _callback() -> CallbackSchema:
    return CallbackSchema(tool="t")


async def test_callback_job_runs_callback_on_success(conn, monkeypatch):
    job = finished_job(conn, {"n": 3})
    seen: list[tuple[Any, Any]] = []

    async def fake_callback_execution(result: Any, callback: Any, *, settings: Any) -> str:
        seen.append((result, callback))
        return "chained"

    monkeypatch.setattr(tasks, "callback_execution", fake_callback_execution)

    callback = CallbackSchema(tool="next_tool")
    assert await tasks.callback_job(job.id, callback) == "chained"
    assert seen == [({"n": 3}, callback)]


async def test_callback_job_raises_on_a_failed_primary_with_its_stored_traceback(conn):
    job = failed_job(conn, "job failed hard")
    with pytest.raises(RuntimeError, match=rf"^callback predecessor job {job.id} failed: job failed hard$"):
        await tasks.callback_job(job.id, _callback())


async def test_callback_job_failed_primary_without_a_stored_traceback_says_so(conn):
    job = job_in(conn, JobStatus.FAILED)
    with pytest.raises(RuntimeError, match=rf"^callback predecessor job {job.id} failed: no failure details retained$"):
        await tasks.callback_job(job.id, _callback())


async def test_callback_job_raises_on_an_unfinished_primary(conn):
    job = job_in(conn, JobStatus.STARTED)
    with pytest.raises(RuntimeError, match=rf"^callback predecessor job {job.id} is still started$"):
        await tasks.callback_job(job.id, _callback())


async def test_callback_job_raises_on_a_primary_ended_without_a_result(conn):
    job = job_in(conn, JobStatus.STOPPED)
    expected = rf"^callback predecessor job {job.id} did not complete \(status: stopped\)$"
    with pytest.raises(RuntimeError, match=expected):
        await tasks.callback_job(job.id, _callback())


async def test_callback_job_missing_primary_raises(conn):
    with pytest.raises(RuntimeError, match=r"^callback predecessor job job-1 not found$"):
        await tasks.callback_job("job-1", _callback())


async def test_callback_job_never_runs_the_callback_on_a_result_no_longer_retained(conn, monkeypatch):
    job = finished_job_result_gone(conn)
    ran: list[Any] = []

    async def fake_callback_execution(result: Any, callback: Any, *, settings: Any) -> None:
        ran.append(result)

    monkeypatch.setattr(tasks, "callback_execution", fake_callback_execution)
    with pytest.raises(
        RuntimeError, match=rf"^callback predecessor job {job.id} finished, but its result is no longer retained$"
    ):
        await tasks.callback_job(job.id, _callback())
    assert ran == []


# --- the callback runs under the followed run's door context ---------------


async def test_callback_job_that_asks_parks_under_the_forwarded_identity(app, conn):
    # A dequeued callback whose tool asks parks under the carried identity + subject and hands back the
    # re-park sentinel — the ask is never returned as the callback's value.
    job = finished_job(conn, {"value": 3})
    sentinel = SuspendedInteraction(interaction_id="i-1", caller_interaction_ids=["i-1"])
    app.interactions.park_sentinel = sentinel

    out = await tasks.callback_job(job.id, CallbackSchema(tool="follow", carried_kwargs=dict(_FORWARDED)))

    assert out is sentinel
    assert app.interactions.binds == [("continuation", "svc", "fp-1")]
    assert app.interactions.visit_calls[0].receives_outcome is False
    assert app.interactions.visit_calls[0].context.door == "continuation"
