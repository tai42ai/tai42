"""Callback rendering and execution semantics."""

from __future__ import annotations

import time

import pytest
from fastmcp import Context
from tai42_contract.template import TemplatedText, TemplateNotFoundError
from tai42_kit.backend import CallbackSchema, callback_execution, prepare_backend_kwargs
from tai42_kit.settings.cache_registry import reset_all_settings
from tai42_kit.utils.data import JqBudgetExceededError
from tai42_kit.utils.data.jq_util import run_jq_first
from tai42_kit.utils.detached_util import in_detached_run

from tai42_backend_rq.settings import rq_settings


async def test_rendered_fields_default_to_empty():
    callback = CallbackSchema(tool="t")
    assert await callback.rendered_condition() == ""
    assert await callback.rendered_expr() == ""


async def test_rendered_fields_use_inline_content(app):
    callback = CallbackSchema(
        tool="t",
        condition=TemplatedText(content=". > 5"),
        expr=TemplatedText(content="{value: .}"),
    )
    assert await callback.rendered_condition() == ". > 5"
    assert await callback.rendered_expr() == "{value: .}"


async def test_rendered_fields_resolve_template_ids(app):
    app.storage.resource_manager.templates["cond-1"] = ". != null"
    callback = CallbackSchema(tool="t", condition=TemplatedText(id="cond-1"))
    assert await callback.rendered_condition() == ". != null"


async def test_rendered_condition_unknown_id_raises(app):
    # A by-id condition whose id resolves to nothing raises loudly instead of
    # silently rendering an empty condition.
    callback = CallbackSchema(tool="t", condition=TemplatedText(id="missing"))
    with pytest.raises(TemplateNotFoundError, match="which could not be fetched"):
        await callback.rendered_condition()


async def test_callback_execution_condition_failure_returns_none(app):
    callback = CallbackSchema(tool="next", condition=TemplatedText(content=". > 5"))
    assert await callback_execution(3, callback, settings=rq_settings()) is None
    assert app.tools.run_calls == []


async def test_callback_execution_runs_tool_with_expr_output(app):
    app.tools.run_result = "chained-result"
    callback = CallbackSchema(
        tool="next",
        condition=TemplatedText(content=". > 5"),
        expr=TemplatedText(content="{value: .}"),
    )

    result = await callback_execution(10, callback, settings=rq_settings())
    assert result == "chained-result"
    assert app.tools.run_calls == [("next", {"value": 10})]


async def test_callback_execution_runs_tool_detached(app):
    # A worker execution has no live caller, so the callback's tool observes the
    # detached flag set; the flag never leaks past the callback.
    app.tools.run_result = "chained-result"
    callback = CallbackSchema(
        tool="next",
        condition=TemplatedText(content=". > 5"),
        expr=TemplatedText(content="{value: .}"),
    )

    await callback_execution(10, callback, settings=rq_settings())

    assert app.tools.detached_seen == [True]
    assert app.tools.offloads == [True]
    assert in_detached_run() is False


async def test_callback_execution_without_condition_always_runs(app):
    app.tools.run_result = "ok"
    callback = CallbackSchema(tool="next", expr=TemplatedText(content="{value: .}"))
    assert await callback_execution(1, callback, settings=rq_settings()) == "ok"


async def test_callback_execution_without_tool_returns_expr_output(app):
    callback = CallbackSchema(expr=TemplatedText(content="{doubled: (. * 2)}"))
    assert await callback_execution(4, callback, settings=rq_settings()) == {"doubled": 8}
    assert app.tools.run_calls == []


async def test_callback_execution_without_expr_passes_empty_kwargs(app):
    app.tools.run_result = "ran"
    callback = CallbackSchema(tool="next")
    assert await callback_execution({"anything": 1}, callback, settings=rq_settings()) == "ran"
    assert app.tools.run_calls == [("next", {})]


async def test_prepare_backend_kwargs_injects_tool_name():
    async def sample(x: int) -> int:
        return x

    kwargs = await prepare_backend_kwargs(sample, "backend_tool_name", "sample", {"x": 1})
    assert kwargs == {"x": 1, "backend_tool_name": "sample"}


async def test_prepare_backend_kwargs_strips_fastmcp_context():
    async def sample(x: int, ctx: Context) -> int:
        return x

    kwargs = await prepare_backend_kwargs(sample, "backend_tool_name", "sample", {"x": 1, "ctx": object()})
    assert kwargs == {"x": 1, "backend_tool_name": "sample"}


async def test_callback_schema_round_trips_through_validation():
    original = CallbackSchema(
        tool="t",
        condition=TemplatedText(content=". > 1"),
        expr=TemplatedText(content="{a: .}"),
    )
    restored = CallbackSchema.model_validate(original.model_dump())
    assert restored == original


async def test_callback_jq_eval_is_timeout_bounded(app, monkeypatch):
    # The callback path evaluates jq through ``run_jq_first``, so a runaway condition is killed in
    # its worker at JQ_TIMEOUT_SECONDS and JqBudgetExceededError, naming that setting, is raised.
    monkeypatch.setenv("JQ_TIMEOUT_SECONDS", "0.2")
    reset_all_settings()
    try:
        # A first evaluation starts the compute pool, so the timed call measures the budget alone.
        assert await run_jq_first(".", 1) == 1
        callback = CallbackSchema(tool="t", condition=TemplatedText(content="last(range(1e18))"))
        start = time.monotonic()
        with pytest.raises(JqBudgetExceededError, match="JQ_TIMEOUT_SECONDS"):
            await callback_execution(10, callback, settings=rq_settings())
        assert time.monotonic() - start < 1.0
    finally:
        reset_all_settings()


def test_bare_condition_syntax_error_propagates():
    """A broken jq filter raises loudly instead of silently passing."""
    import asyncio

    callback = CallbackSchema(tool="t", condition=TemplatedText(content="((broken"))
    with pytest.raises(ValueError, match="syntax error"):
        asyncio.run(callback_execution(1, callback, settings=rq_settings()))
