"""``tool_execution`` / ``callback_job`` worker functions and the callback glue."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock

import pytest
from arq.jobs import JobStatus
from tai42_contract.interactions import SuspendedInteraction
from tai42_contract.template import TemplatedText, TemplateNotFoundError
from tai42_kit.backend import CallbackSchema, callback_execution, prepare_backend_kwargs
from tai42_kit.settings.cache_registry import reset_all_settings
from tai42_kit.utils.data import JqBudgetExceededError
from tai42_kit.utils.detached_util import in_detached_run
from tai42_kit.utils.schedule_subject import (
    FORWARDED_STATE_CONTEXT_ARG,
    SCHEDULE_RUNS_AS_ARG,
    SCHEDULE_RUNS_AS_FINGERPRINT_ARG,
)

from tai42_backend_arq import tasks
from tai42_backend_arq.settings import ArqSettings, TaskFailedError, arq_settings
from tai42_backend_arq.task_door import ArqTaskDoor

from .conftest import FakeJob, backend_tools, built_worker, handle_of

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


class _Ctx:
    def __init__(self, *, confirms: bool = True) -> None:
        self.enqueued: list[tuple[Any, ...]] = []
        self.confirms = confirms

    async def enqueue_job(self, *args: Any, **kwargs: Any) -> Any:
        """Record the call; answer as arq does, ``None`` where it did not confirm the job as queued."""
        self.enqueued.append(args)
        return object() if self.confirms else None


# -- tool_execution --------------------------------------------------------------------


async def test_tool_execution_runs_named_tool(stub_app) -> None:
    stub_app.tools.reply = AsyncMock(return_value={"out": 1})
    ctx = {"redis": _Ctx(), "job_id": "job-9", tasks.JOB_TIMEOUT_KEY: 300}

    out = await tasks.tool_execution(ctx, {"backend_tool_name": "mytool", "text": "hi"})

    assert out == {"out": 1}
    stub_app.tools.reply.assert_awaited_once_with("mytool", {"text": "hi"})


async def test_tool_execution_chains_the_callback_after_the_tool_succeeds(stub_app) -> None:
    stub_app.tools.reply = AsyncMock(return_value={"out": 1})
    redis = _Ctx()
    ctx = {"redis": redis, "job_id": "job-9", tasks.JOB_TIMEOUT_KEY: 300}

    await tasks.tool_execution(ctx, {"backend_tool_name": "mytool", "callback_kwargs": {"tool": "next"}})

    assert redis.enqueued == [("callback_job", "job-9", {"tool": "next"})]


async def test_tool_execution_fails_when_its_callback_was_not_confirmed_as_queued(stub_app) -> None:
    stub_app.tools.reply = AsyncMock(return_value={"out": 1})
    ctx = {"redis": _Ctx(confirms=False), "job_id": "job-9", tasks.JOB_TIMEOUT_KEY: 300}

    with pytest.raises(RuntimeError, match=r"^arq did not confirm that the callback of job job-9 was queued$"):
        await tasks.tool_execution(ctx, {"backend_tool_name": "mytool", "callback_kwargs": {"tool": "next"}})


async def test_tool_execution_chains_no_callback_when_the_tool_fails(stub_app) -> None:
    stub_app.tools.reply = AsyncMock(side_effect=RuntimeError("tool blew up"))
    redis = _Ctx()
    ctx = {"redis": redis, "job_id": "job-9", tasks.JOB_TIMEOUT_KEY: 300}

    with pytest.raises(RuntimeError, match="tool blew up"):
        await tasks.tool_execution(ctx, {"backend_tool_name": "mytool", "callback_kwargs": {"tool": "next"}})

    assert redis.enqueued == []


# -- callback_job ------------------------------------------------------------------------

_CALLBACK_CTX: dict[str, Any] = {"redis": object(), tasks.JOB_TIMEOUT_KEY: 300}


def _bind_job(monkeypatch, job: FakeJob, callback_timeout: int = 5) -> None:
    monkeypatch.setattr(tasks, "job_handle", handle_of(lambda *a, **kw: job))
    monkeypatch.setattr(tasks, "arq_settings", lambda: ArqSettings(callback_timeout=callback_timeout))


async def test_callback_job_runs_callback_over_result(monkeypatch, stub_app) -> None:
    _bind_job(monkeypatch, FakeJob(statuses=[JobStatus.complete], result={"value": 3}))
    stub_app.tools.reply = AsyncMock(return_value="chained")

    out = await tasks.callback_job(
        _CALLBACK_CTX,
        "job-1",
        {"tool": "next_tool", "expr": {"content": "{v: .value}"}},
    )

    assert out == "chained"
    stub_app.tools.reply.assert_awaited_once_with("next_tool", {"v": 3})


async def test_callback_job_raises_on_a_missing_predecessor(monkeypatch) -> None:
    _bind_job(monkeypatch, FakeJob(statuses=[JobStatus.not_found], result=None))
    with pytest.raises(RuntimeError, match=r"^callback predecessor job job-1 not found$"):
        await tasks.callback_job(_CALLBACK_CTX, "job-1", CallbackSchema())


async def test_callback_job_raises_on_a_predecessor_unfinished_at_the_timeout(monkeypatch) -> None:
    _bind_job(monkeypatch, FakeJob(statuses=[JobStatus.in_progress], result=None), callback_timeout=0)
    with pytest.raises(TimeoutError, match=r"^callback predecessor job job-1 still in_progress after 0 seconds$"):
        await tasks.callback_job(_CALLBACK_CTX, "job-1", CallbackSchema())


async def test_a_callback_job_is_cut_ahead_of_its_budget_its_wait_for_the_predecessor_included(monkeypatch) -> None:
    # The budget of one second is cut half way, long before the wait for the predecessor would give up.
    monkeypatch.setattr(
        tasks, "job_handle", handle_of(lambda *a, **kw: FakeJob(statuses=[JobStatus.in_progress] * 1000, result=None))
    )
    monkeypatch.setattr(tasks, "arq_settings", lambda: ArqSettings(callback_timeout=30))
    with pytest.raises(TimeoutError, match="the run exceeded its 1s time budget"):
        await tasks.callback_job({**_CALLBACK_CTX, tasks.JOB_TIMEOUT_KEY: 1}, "job-1", {"tool": "t"})


async def test_callback_job_propagates_unexpected_poll_error(monkeypatch) -> None:
    # An unexpected polling error (a Redis fault reading the predecessor's status)
    # is not a domain outcome: it propagates so arq marks the callback job failed.
    _bind_job(monkeypatch, FakeJob(statuses=[ConnectionError("redis gone")], result=None))
    with pytest.raises(ConnectionError, match="redis gone"):
        await tasks.callback_job(_CALLBACK_CTX, "job-1", CallbackSchema())


async def test_callback_job_raises_the_failed_predecessors_failure(monkeypatch) -> None:
    _bind_job(
        monkeypatch,
        FakeJob(statuses=[JobStatus.complete], result=TaskFailedError("ValueError", "ValueError('job failed')", None)),
    )
    with pytest.raises(TaskFailedError, match="job failed"):
        await tasks.callback_job(_CALLBACK_CTX, "job-1", CallbackSchema())


async def test_callback_job_raises_when_callback_execution_fails(monkeypatch, stub_app) -> None:
    # The predecessor succeeds, but the callback's own execution fails: that
    # follow-up delivery failure raises into arq's failed-job machinery rather
    # than being swallowed into a status dict.
    _bind_job(monkeypatch, FakeJob(statuses=[JobStatus.complete], result={"value": 3}))
    monkeypatch.setattr(tasks, "callback_execution", AsyncMock(side_effect=RuntimeError("callback blew up")))
    with pytest.raises(RuntimeError, match="callback blew up"):
        await tasks.callback_job(_CALLBACK_CTX, "job-1", CallbackSchema(tool="next"))


async def test_callback_job_raises_an_aborted_predecessor_as_a_failure(monkeypatch) -> None:
    """An aborted predecessor replays its stored abort as a revived ``CancelledError``; the
    callback job raises it as ``TaskFailedError`` with the stored detail instead of letting it
    read as a cancellation of the callback job itself."""
    _bind_job(monkeypatch, FakeJob(statuses=[JobStatus.complete], result=asyncio.CancelledError("CancelledError()")))
    with pytest.raises(TaskFailedError, match=r"CancelledError\(\)"):
        await tasks.callback_job(_CALLBACK_CTX, "job-1", CallbackSchema())


# -- the worker's own time limit -----------------------------------------------------------


# arq's own ``Worker.close`` closes its pool through redis-py's deprecated ``close``.
@pytest.mark.filterwarnings("ignore:Call to deprecated close:DeprecationWarning")
@pytest.mark.parametrize("callback", [None, CallbackSchema(tool="slow")], ids=["tool", "callback"])
async def test_a_job_runs_under_the_time_limit_its_worker_was_started_with(
    monkeypatch, stub_app, queue, bind_pool, callback: CallbackSchema | None
) -> None:
    bind_pool(queue)
    monkeypatch.setenv("ARQ_TASK_TIMEOUT", "1")
    reset_all_settings()
    ended: list[str] = []

    async def body(name: str, arguments: dict[str, Any]) -> str:
        if name == "slow":
            await asyncio.sleep(1.2)
        ended.append(name)
        return name

    stub_app.tools.reply = body
    first = "slow" if callback is None else "quick"
    await ArqTaskDoor().submit((), {arq_settings().tool_name_arg: first}, {}, callback)

    async with built_worker("--burst", "--job-timeout", "30") as runtime:
        await asyncio.wait_for(runtime.run_on_loop(), 10)

    assert await backend_tools().backend_list_failed_tasks() == []
    assert ended == (["slow"] if callback is None else ["quick", "slow"])


# -- callback_execution -------------------------------------------------------------------


async def test_callback_condition_pass_runs_tool(stub_app) -> None:
    stub_app.tools.reply = AsyncMock(return_value="ran")
    cb = CallbackSchema(
        condition=TemplatedText(content=".ok"),
        expr=TemplatedText(content="{x: .value}"),
        tool="next",
    )

    out = await callback_execution({"ok": True, "value": 5}, cb, settings=arq_settings())

    assert out == "ran"
    stub_app.tools.reply.assert_awaited_once_with("next", {"x": 5})


async def test_callback_runs_tool_detached(stub_app) -> None:
    # A worker execution has no live caller, so the callback's tool observes the
    # detached flag set; the flag never leaks past the callback.
    cb = CallbackSchema(
        condition=TemplatedText(content=".ok"),
        expr=TemplatedText(content="{x: .value}"),
        tool="next",
    )

    await callback_execution({"ok": True, "value": 5}, cb, settings=arq_settings())

    assert stub_app.tools.detached_seen == [True]
    assert stub_app.tools.offloads == [True]
    assert in_detached_run() is False


async def test_callback_condition_fail_returns_none(stub_app) -> None:
    cb = CallbackSchema(
        condition=TemplatedText(content=".ok"),
        expr=TemplatedText(content="{x: .value}"),
        tool="next",
    )
    out = await callback_execution({"ok": False, "value": 5}, cb, settings=arq_settings())
    assert out is None
    stub_app.tools.reply.assert_not_called()


async def test_callback_condition_empty_pipeline_skips(stub_app) -> None:
    # A condition that evaluates to an EMPTY pipeline (emits nothing) must skip the
    # callback (return None) rather than crash with the opaque RuntimeError.
    cb = CallbackSchema(
        condition=TemplatedText(content=".errors[] | select(.fatal)"),
        expr=TemplatedText(content="{x: .value}"),
        tool="next",
    )
    out = await callback_execution({"errors": [{"fatal": False}], "value": 5}, cb, settings=arq_settings())
    assert out is None
    stub_app.tools.reply.assert_not_called()


async def test_callback_expr_empty_pipeline_yields_empty_mapping(stub_app) -> None:
    # An expr that evaluates to an EMPTY pipeline yields {} (default), passed to the
    # tool as {} — never the opaque RuntimeError.
    stub_app.tools.reply = AsyncMock(return_value="ran")
    cb = CallbackSchema(
        condition=TemplatedText(content=".ok"),
        expr=TemplatedText(content=".errors[] | select(.fatal)"),
        tool="next",
    )
    out = await callback_execution({"ok": True, "errors": [{"fatal": False}]}, cb, settings=arq_settings())
    assert out == "ran"
    stub_app.tools.reply.assert_awaited_once_with("next", {})


async def test_callback_without_tool_returns_expr_output() -> None:
    cb = CallbackSchema(expr=TemplatedText(content="{doubled: (.value * 2)}"))
    out = await callback_execution({"value": 4}, cb, settings=arq_settings())
    assert out == {"doubled": 8}


async def test_callback_without_expr_yields_empty_kwargs(stub_app) -> None:
    stub_app.tools.reply = AsyncMock(return_value="ran")
    cb = CallbackSchema(tool="next")
    out = await callback_execution({"value": 4}, cb, settings=arq_settings())
    assert out == "ran"
    stub_app.tools.reply.assert_awaited_once_with("next", {})


async def test_callback_jq_eval_is_timeout_bounded(stub_app, monkeypatch) -> None:
    # The callback path evaluates jq through ``run_jq_first``, so a runaway condition is killed in
    # its worker at JQ_TIMEOUT_SECONDS and JqBudgetExceededError, naming that setting, is raised.
    monkeypatch.setenv("JQ_TIMEOUT_SECONDS", "0.2")
    reset_all_settings()
    try:
        cb = CallbackSchema(
            condition=TemplatedText(content="last(range(1e18))"),
            expr=TemplatedText(content="{x: .value}"),
            tool="next",
        )
        with pytest.raises(JqBudgetExceededError, match=r"exceeded 0\.2s \(JQ_TIMEOUT_SECONDS\)"):
            await callback_execution({"ok": True, "value": 5}, cb, settings=arq_settings())
    finally:
        reset_all_settings()


# -- prepare_backend_kwargs / render methods -----------------------------------------------


async def test_prepare_backend_kwargs_injects_tool_name() -> None:
    async def tool(a: int) -> int:
        return a

    out = await prepare_backend_kwargs(tool, "backend_tool_name", "tool", {"a": 1})
    assert out == {"a": 1, "backend_tool_name": "tool"}


async def test_rendered_fields_resolve_through_resource_manager() -> None:
    cb = CallbackSchema(condition=TemplatedText(content=".ok"), expr=TemplatedText(content=".x"))
    assert await cb.rendered_condition() == ".ok"
    assert await cb.rendered_expr() == ".x"
    empty = CallbackSchema()
    assert await empty.rendered_condition() == ""
    assert await empty.rendered_expr() == ""


async def test_rendered_condition_resolves_template_id(stub_app) -> None:
    # A by-id condition resolves through the resource manager's stored template map.
    stub_app.storage.resource_manager.templates["cond-1"] = ".ok"
    cb = CallbackSchema(condition=TemplatedText(id="cond-1"))
    assert await cb.rendered_condition() == ".ok"


async def test_rendered_condition_unknown_id_raises(stub_app) -> None:
    # A by-id condition whose id resolves to nothing raises loudly instead of
    # silently rendering an empty condition.
    cb = CallbackSchema(condition=TemplatedText(id="missing"))
    with pytest.raises(TemplateNotFoundError, match="which could not be fetched"):
        await cb.rendered_condition()


# -- the callback carries the followed run's door context --------------------------------


async def test_callback_job_that_asks_parks_under_the_forwarded_identity(monkeypatch, stub_app) -> None:
    # A dequeued callback whose tool asks parks under the carried identity + context and hands back the
    # re-park sentinel — the ask is never returned as the callback's value.
    sentinel = SuspendedInteraction(interaction_id="i-1", caller_interaction_ids=["i-1"])
    stub_app.interactions.park_sentinel = sentinel
    _bind_job(monkeypatch, FakeJob(statuses=[JobStatus.complete], result={"value": 3}))
    cb = CallbackSchema(tool="follow", carried_kwargs=dict(_FORWARDED))

    out = await tasks.callback_job(_CALLBACK_CTX, "job-1", cb)

    assert out is sentinel
    assert stub_app.interactions.binds == [("continuation", "svc", "fp-1")]
    assert stub_app.interactions.visit_calls[0].receives_outcome is False
    assert stub_app.interactions.visit_calls[0].context.door == "continuation"
