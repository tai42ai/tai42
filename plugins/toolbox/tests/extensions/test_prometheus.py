"""Tests for the ``prometheus_metrics`` tool extension."""

import asyncio
import importlib
import inspect
import sys
import threading

import pytest
from fastmcp.exceptions import ValidationError
from fastmcp.tools import FunctionTool
from prometheus_client import REGISTRY
from tai42_contract.extensions import ExtensionKind

import tai42_toolbox.extensions.prometheus as prometheus_module
from tai42_toolbox._internal.extensions.prometheus_counters import prometheus_settings
from tai42_toolbox.extensions.prometheus import prometheus_metrics

from .conftest import FakeTools


def _tool(x: int) -> str:
    return str(x)


def _failing_tool() -> None:
    raise ValueError("boom")


class _ResultWithError:
    """A result carrying ``is_error=True``; the metrics wrapper derives success from
    whether the call raised, ignoring this field."""

    is_error = True


def test_registers_as_wrapper_named_prometheus_metrics(capture_registration):
    assert capture_registration(prometheus_module) == [("prometheus_metrics", ExtensionKind.WRAPPER, False)]


def test_declares_no_reserved_params():
    assert getattr(prometheus_metrics, "reserved_params", None) is None


def test_composed_signature_equals_original_exactly():
    original = inspect.signature(_tool)
    composed = inspect.signature(prometheus_metrics(_tool, "tool", "desc"))
    assert composed == original


def test_a_refused_argument_is_told_under_the_tools_name():
    branch = prometheus_metrics(_tool, "some-tool", "desc")
    with pytest.raises(ValidationError, match=r"call\[some_tool\]"):
        asyncio.run(FunctionTool.from_function(branch).run({"x": "y"}))


def test_counter_increments_on_call(bind_fake_app):
    bind_fake_app(FakeTools(tool_title=lambda func: "TestTitle"))

    async def tool(x: int) -> str:
        return str(x)

    wrapped = prometheus_metrics(tool, "prom_counter_tool", "desc")

    labels = {"title": "TestTitle", "name": "prom_counter_tool", "runtime": prometheus_settings().prometheus_runtime}
    namespace = prometheus_settings().prometheus_metrics_namespace
    sample_name = f"{namespace}_tool_call_count_total"

    before = REGISTRY.get_sample_value(sample_name, labels) or 0.0
    asyncio.run(wrapped(7))
    after = REGISTRY.get_sample_value(sample_name, labels) or 0.0

    assert after - before == 1.0


def test_non_raising_call_counts_as_success_ignoring_is_error(bind_fake_app):
    bind_fake_app(FakeTools(tool_title=lambda func: "SuccessTitle"))

    async def tool() -> _ResultWithError:
        return _ResultWithError()

    wrapped = prometheus_metrics(tool, "prom_success_tool", "desc")

    labels = {"title": "SuccessTitle", "name": "prom_success_tool", "runtime": prometheus_settings().prometheus_runtime}
    namespace = prometheus_settings().prometheus_metrics_namespace
    error_sample = f"{namespace}_tool_error_count_total"

    before = REGISTRY.get_sample_value(error_sample, labels) or 0.0
    result = asyncio.run(wrapped())
    after = REGISTRY.get_sample_value(error_sample, labels) or 0.0

    assert isinstance(result, _ResultWithError)
    assert after - before == 0.0


def test_wraps_a_synchronous_tool(bind_fake_app):
    bind_fake_app(FakeTools(tool_title=lambda func: "SyncTitle"))

    def tool(x: int) -> str:
        return str(x)

    wrapped = prometheus_metrics(tool, "prom_sync_tool", "desc")

    labels = {"title": "SyncTitle", "name": "prom_sync_tool", "runtime": prometheus_settings().prometheus_runtime}
    namespace = prometheus_settings().prometheus_metrics_namespace
    sample_name = f"{namespace}_tool_call_count_total"

    before = REGISTRY.get_sample_value(sample_name, labels) or 0.0
    assert asyncio.run(wrapped(7)) == "7"
    after = REGISTRY.get_sample_value(sample_name, labels) or 0.0

    assert after - before == 1.0


def test_the_loop_goes_on_while_a_plain_tool_blocks(bind_fake_app):
    bind_fake_app(FakeTools(tool_title=lambda func: "BlockingTitle"))
    released = threading.Event()

    def tool() -> bool:
        return released.wait(timeout=5)

    wrapped = prometheus_metrics(tool, "prom_blocking_tool", "desc")

    async def run() -> bool:
        asyncio.get_running_loop().call_soon(released.set)
        return await wrapped()

    assert asyncio.run(run()) is True


def test_a_metered_tool_answers_and_counts_after_the_package_is_imported_again(bind_fake_app, monkeypatch):
    bind_fake_app(FakeTools(tool_title=lambda func: "AgainTitle"))
    settings = prometheus_settings()
    labels = {"title": "AgainTitle", "name": "prom_again_tool", "runtime": settings.prometheus_runtime}
    sample_name = f"{settings.prometheus_metrics_namespace}_tool_call_count_total"

    def tool(x: int) -> str:
        return str(x)

    before_import = prometheus_metrics(tool, "prom_again_tool", "desc")
    before = REGISTRY.get_sample_value(sample_name, labels) or 0.0
    assert asyncio.run(before_import(7)) == "7"

    for name in [name for name in sys.modules if name.split(".")[0] == "tai42_toolbox"]:
        monkeypatch.delitem(sys.modules, name)
    again = importlib.import_module("tai42_toolbox.extensions.prometheus")
    assert again is not prometheus_module
    after_import = again.prometheus_metrics(tool, "prom_again_tool", "desc")

    assert asyncio.run(after_import(8)) == "8"
    assert asyncio.run(before_import(9)) == "9"
    assert (REGISTRY.get_sample_value(sample_name, labels) or 0.0) - before == 3.0


def test_the_error_count_says_what_it_counts(bind_fake_app):
    bind_fake_app(FakeTools(tool_title=lambda func: "HelpTitle"))
    with pytest.raises(ValueError, match="boom"):
        asyncio.run(prometheus_metrics(_failing_tool, "prom_help_tool", "desc")())

    name = f"{prometheus_settings().prometheus_metrics_namespace}_tool_error_count"
    [help_text] = [metric.documentation for metric in REGISTRY.collect() if metric.name == name]
    assert "raised" in help_text
    assert "error result is not counted" in help_text


def test_raising_call_counts_error_and_propagates(bind_fake_app):
    bind_fake_app(FakeTools(tool_title=lambda func: "FailTitle"))

    async def tool() -> None:
        raise ValueError("boom")

    wrapped = prometheus_metrics(tool, "prom_fail_tool", "desc")

    labels = {"title": "FailTitle", "name": "prom_fail_tool", "runtime": prometheus_settings().prometheus_runtime}
    namespace = prometheus_settings().prometheus_metrics_namespace
    error_sample = f"{namespace}_tool_error_count_total"

    before = REGISTRY.get_sample_value(error_sample, labels) or 0.0
    with pytest.raises(ValueError, match="boom"):
        asyncio.run(wrapped())
    after = REGISTRY.get_sample_value(error_sample, labels) or 0.0

    assert after - before == 1.0


def test_a_failure_of_an_awaitable_a_plain_tool_returns_counts_as_an_error(bind_fake_app):
    bind_fake_app(FakeTools(tool_title=lambda func: "AwaitedTitle"))

    async def answer() -> None:
        raise ValueError("boom")

    def tool():
        return answer()

    wrapped = prometheus_metrics(tool, "prom_awaited_tool", "desc")

    settings = prometheus_settings()
    labels = {"title": "AwaitedTitle", "name": "prom_awaited_tool", "runtime": settings.prometheus_runtime}
    error_sample = f"{settings.prometheus_metrics_namespace}_tool_error_count_total"

    before = REGISTRY.get_sample_value(error_sample, labels) or 0.0
    with pytest.raises(ValueError, match="boom"):
        asyncio.run(wrapped())
    after = REGISTRY.get_sample_value(error_sample, labels) or 0.0

    assert after - before == 1.0
