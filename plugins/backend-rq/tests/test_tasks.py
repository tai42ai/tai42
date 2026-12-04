"""The job functions and the enqueue option mapping."""

from __future__ import annotations

import base64
import pickle
import zlib
from typing import Any

import pytest
from rq.job import JobStatus
from tai42_contract.interactions import SuspendedInteraction
from tai42_kit.backend import CallbackSchema
from tai42_kit.utils.schedule_subject import (
    FORWARDED_STATE_CONTEXT_ARG,
    SCHEDULE_RUNS_AS_ARG,
    SCHEDULE_RUNS_AS_FINGERPRINT_ARG,
)

from tai42_backend_rq import tasks
from tai42_backend_rq.settings import rq_settings

from .conftest import FakeAsyncRedis, _patch_redis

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


async def test_tool_execution_dispatches_the_tool(app):
    app.tools.run_result = {"out": 1}

    arg_name = rq_settings().tool_name_arg
    result = await tasks.tool_execution(**{arg_name: "my_tool", "x": 5})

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


async def test_tool_execution_raises_the_tool_s_error(app):
    app.tools.run_error = RuntimeError("tool blew up")

    arg_name = rq_settings().tool_name_arg
    with pytest.raises(RuntimeError, match="tool blew up"):
        await tasks.tool_execution(**{arg_name: "my_tool"})


# --- callback_job ------------------------------------------------------------


def _patch_primary(monkeypatch, status: JobStatus | None, stream: list[Any] | None = None) -> None:
    """Hold the primary job ``job-1`` at ``status`` (none for ``None``) with its result stream."""
    settings = rq_settings()
    hashes = {} if status is None else {settings.rq_job_key("job-1"): {"status": status.encode()}}
    streams = {} if stream is None else {settings.rq_result_key("job-1"): stream}
    _patch_redis(monkeypatch, FakeAsyncRedis(hashes=hashes, streams=streams))


def _returned(value: Any) -> list[Any]:
    return [(b"0-1", {b"return_value": base64.b64encode(pickle.dumps(value))})]


async def test_callback_job_runs_callback_on_success(monkeypatch):
    _patch_primary(monkeypatch, JobStatus.FINISHED, _returned({"n": 3}))
    seen: list[tuple[Any, Any]] = []

    async def fake_callback_execution(result: Any, callback: Any, *, settings: Any) -> str:
        seen.append((result, callback))
        return "chained"

    monkeypatch.setattr(tasks, "callback_execution", fake_callback_execution)

    callback = CallbackSchema(tool="next_tool")
    assert await tasks.callback_job("job-1", callback) == "chained"
    assert seen == [({"n": 3}, callback)]


async def test_callback_job_raises_on_a_failed_primary_with_its_traceback_text(monkeypatch):
    exc_string = base64.b64encode(zlib.compress(b"job failed hard"))
    _patch_primary(monkeypatch, JobStatus.FAILED, [(b"0-1", {b"exc_string": exc_string})])
    with pytest.raises(RuntimeError, match=r"^Task job-1 failed: job failed hard$"):
        await tasks.callback_job("job-1", CallbackSchema(tool="t"))


async def test_callback_job_raises_on_an_unfinished_primary(monkeypatch):
    _patch_primary(monkeypatch, JobStatus.STARTED)
    with pytest.raises(RuntimeError, match=r"^callback predecessor job job-1 is still started$"):
        await tasks.callback_job("job-1", CallbackSchema(tool="t"))


async def test_callback_job_raises_on_a_missing_primary(monkeypatch):
    _patch_primary(monkeypatch, None)
    with pytest.raises(RuntimeError, match=r"^Task job-1 not found$"):
        await tasks.callback_job("job-1", CallbackSchema(tool="t"))


async def test_callback_job_raises_on_a_primary_whose_result_is_no_longer_held(monkeypatch):
    _patch_primary(monkeypatch, JobStatus.FINISHED)
    with pytest.raises(RuntimeError, match=r"^No result found for task job-1 in stream "):
        await tasks.callback_job("job-1", CallbackSchema(tool="t"))


# --- the callback runs under the followed run's door context ---------------


async def test_callback_job_that_asks_parks_under_the_forwarded_identity(app, monkeypatch):
    # A dequeued callback whose tool asks parks under the carried identity + context and hands back the
    # re-park sentinel — the ask is never returned as the callback's value.
    _patch_primary(monkeypatch, JobStatus.FINISHED, _returned({"value": 3}))
    sentinel = SuspendedInteraction(interaction_id="i-1", caller_interaction_ids=["i-1"])
    app.interactions.park_sentinel = sentinel

    out = await tasks.callback_job("job-1", CallbackSchema(tool="follow", carried_kwargs=dict(_FORWARDED)))

    assert out is sentinel
    assert app.interactions.binds == [("continuation", "svc", "fp-1")]
    assert app.interactions.visit_calls[0].receives_outcome is False
    assert app.interactions.visit_calls[0].context.door == "continuation"
