"""Callback glue: rendering, condition gating, and kwarg preparation."""

from __future__ import annotations

import pytest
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

from tai42_backend_celery.core.settings import celery_settings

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


async def test_prepare_backend_kwargs_injects_tool_name() -> None:
    def some_tool(a: int, b: str = "x") -> None: ...

    kwargs = await prepare_backend_kwargs(some_tool, "backend_tool_name", "some_tool", {"a": 1})
    assert kwargs == {"a": 1, "backend_tool_name": "some_tool"}


async def test_rendered_fields_go_through_resource_manager(stub_app) -> None:
    # A by-id condition/expr resolves through the resource manager's stored template map.
    stub_app.storage.resource_manager.templates["cond-1"] = ". > 0"
    stub_app.storage.resource_manager.templates["expr-1"] = "{value: .}"
    callback = CallbackSchema(condition=TemplatedText(id="cond-1"), expr=TemplatedText(id="expr-1"))
    assert await callback.rendered_condition() == ". > 0"
    assert await callback.rendered_expr() == "{value: .}"


async def test_rendered_condition_unknown_id_raises(stub_app) -> None:
    # A by-id condition whose id resolves to nothing raises loudly instead of
    # silently rendering an empty condition.
    callback = CallbackSchema(condition=TemplatedText(id="missing"))
    with pytest.raises(TemplateNotFoundError, match="which could not be fetched"):
        await callback.rendered_condition()


async def test_condition_failure_returns_none(stub_app) -> None:
    callback = CallbackSchema(
        condition=TemplatedText(content=".k == 2"),
        expr=TemplatedText(content="."),
        tool="follow_up",
    )
    result = await callback_execution({"k": 1}, callback, settings=celery_settings())
    assert result is None
    assert stub_app.tools.run_calls == []


async def test_empty_condition_passes_and_runs_tool(stub_app) -> None:
    stub_app.tools.run_result = {"ran": True}
    callback = CallbackSchema(expr=TemplatedText(content="{payload: .}"), tool="follow_up")
    result = await callback_execution(7, callback, settings=celery_settings())
    assert result == {"ran": True}
    assert stub_app.tools.run_calls == [("follow_up", {"payload": 7})]


async def test_callback_runs_tool_detached(stub_app) -> None:
    # A worker execution has no live caller, so the callback's tool observes the
    # detached flag set; the flag never leaks past the callback.
    stub_app.tools.run_result = {"ran": True}
    callback = CallbackSchema(expr=TemplatedText(content="{payload: .}"), tool="follow_up")

    await callback_execution(7, callback, settings=celery_settings())

    assert stub_app.tools.detached_seen == [True]
    assert stub_app.tools.offloads == [True]
    assert in_detached_run() is False


async def test_no_tool_returns_expression_output(stub_app) -> None:
    callback = CallbackSchema(condition=TemplatedText(content=". > 1"), expr=TemplatedText(content=". * 2"))
    result = await callback_execution(3, callback, settings=celery_settings())
    assert result == 6
    assert stub_app.tools.run_calls == []


async def test_empty_expr_yields_empty_mapping(stub_app) -> None:
    stub_app.tools.run_result = "done"
    callback = CallbackSchema(tool="follow_up")
    result = await callback_execution(3, callback, settings=celery_settings())
    assert result == "done"
    assert stub_app.tools.run_calls == [("follow_up", {})]


async def test_callback_jq_eval_is_timeout_bounded(stub_app, monkeypatch) -> None:
    # The callback path evaluates jq through ``run_jq_first``, so a runaway condition is killed in
    # its worker at JQ_TIMEOUT_SECONDS and JqBudgetExceededError, naming that setting, is raised.
    monkeypatch.setenv("JQ_TIMEOUT_SECONDS", "0.2")
    reset_all_settings()
    try:
        callback = CallbackSchema(
            condition=TemplatedText(content="last(range(1e18))"), expr=TemplatedText(content=". * 2")
        )
        with pytest.raises(JqBudgetExceededError, match=r"exceeded 0\.2s \(JQ_TIMEOUT_SECONDS\)"):
            await callback_execution(3, callback, settings=celery_settings())
    finally:
        reset_all_settings()


async def test_callback_that_asks_parks_under_the_forwarded_identity(stub_app) -> None:
    # A callback carrying its task's identity and context binds that identity as the ``continuation`` door
    # and drives receiver-less; a follow-up that asks hands back the re-park sentinel — never a value.
    sentinel = SuspendedInteraction(interaction_id="i-1", caller_interaction_ids=["i-1"])
    stub_app.interactions.park_sentinel = sentinel
    callback = CallbackSchema(tool="follow", carried_kwargs=dict(_FORWARDED))

    out = await callback_execution({"value": 3}, callback, settings=celery_settings())

    assert out is sentinel
    assert stub_app.interactions.binds == [("continuation", "svc", "fp-1")]
    assert stub_app.interactions.visit_calls[0].receives_outcome is False
    assert stub_app.interactions.visit_calls[0].context.door == "continuation"


async def test_callback_execution_over_a_paused_run_runs_nothing(stub_app):
    paused = SuspendedInteraction(interaction_id="i-1", interaction_ids=["i-1"])
    assert await callback_execution(paused, CallbackSchema(tool="next"), settings=celery_settings()) is None
    assert stub_app.tools.run_calls == []
