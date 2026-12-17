"""Tests for the ``monitor`` builtin tool extension.

Driven through the REAL apply site (``app.app_context`` with a manifest naming
the builtin as an ``extensions_modules`` entry and attaching it via
``extensions: {shout: [monitor]}``):
the WRAPPER schema rule is enforced at bind time, so a clean bind proves the
extension re-presents the tool's input schema unchanged. A recording monitoring
backend — built on the contract ``Monitoring`` protocol — captures the emitted
span so its name / ``SpanKind`` / level are asserted.
"""

from __future__ import annotations

import asyncio
import inspect
from datetime import datetime
from typing import Any

import orjson
import pytest
from fastmcp.utilities.types import get_cached_typeadapter
from tai42_contract.monitoring import (
    Monitoring,
    MonitoringLevel,
    SpanKind,
    TraceContext,
)
from tai42_contract.secrets import SecretValue

from tai42_skeleton.app.instance import app
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.marketplace.compat import CorePluginBootError
from tai42_skeleton.monitoring import (
    init_monitoring,
)

from .._fakes.mcp_surface import clean_server
from .._fakes.otel_monitoring import OtelSpanCapture
from .._fakes.recording_monitoring import RecordingMonitoring

pytestmark = [
    pytest.mark.usefixtures("door_context", "monitoring_registry_cleared", "as_the_platform"),
    pytest.mark.usefixtures(clean_server.__name__),
]

_BUILTIN_MODULE = "tai42_skeleton.extensions.builtin.monitor"


def _manifest(tool: str, *extensions: str, tool_module: str = "tests.app._fixtures.extended_tools") -> Manifest:
    # ``include`` selects the tool; the ``extensions`` map attaches the combo
    # formed by ``extensions`` — no colon parsing.
    return Manifest.model_validate(
        {
            "extensions_modules": [_BUILTIN_MODULE],
            "tools": [
                {
                    "title": "fxt",
                    "module": tool_module,
                    "include": [tool],
                    "extensions": {tool: [list(extensions)]},
                }
            ],
        }
    )


async def _run_secret_roundtrip_monitored() -> Any:
    """Run the secret round-trip tool under the monitor extension, passing it a secret payload."""
    manifest = _manifest("secret_roundtrip", "monitor", tool_module="tests.extensions._fixtures.tools_secret")
    async with app.app_context(manifest):
        return await app.tools.run_tool("secret_roundtrip_monitor", {"payload": SecretValue("in-secret")})


# --- schema identity ----------------------------------------------------------


def test_monitor_presents_identical_input_schema():
    # The composed/presented signature must equal the original's, so the wrapper
    # is schema-transparent (what the apply-site kind enforcement compares).
    manifest = Manifest.model_validate({"extensions_modules": [_BUILTIN_MODULE]})

    def base(text: str, count: int = 2) -> str:
        return text * count

    async def run() -> None:
        async with app.app_context(manifest):
            factory = app._extension_registry.get_extension("monitor")
            monitored = factory(base, "base", "desc")
            assert monitored.__name__ == "base_monitor"
            # Presented signature is byte-identical to the original's.
            assert inspect.signature(monitored) == inspect.signature(base)
            # And so is the derived input JSON schema (the apply-site comparison).
            assert get_cached_typeadapter(monitored).json_schema() == get_cached_typeadapter(base).json_schema()

    asyncio.run(run())


def test_monitor_branch_keeps_raw_hyphenated_name_and_does_not_collide():
    # The branch loop registers a branch by its ``__name__``; a hyphenated tool
    # name must survive to registration, not collapse to its makefun identifier
    # alias (which would rename ``my-tool_monitor`` -> ``my_tool_monitor`` and let
    # ``a-b`` and ``a_b`` collide onto one branch name).
    manifest = Manifest.model_validate({"extensions_modules": [_BUILTIN_MODULE]})

    def base(text: str) -> str:
        return text

    async def run() -> None:
        async with app.app_context(manifest):
            factory = app._extension_registry.get_extension("monitor")
            assert factory(base, "my-tool", "desc").__name__ == "my-tool_monitor"
            hyphen = factory(base, "a-b", "desc").__name__
            underscore = factory(base, "a_b", "desc").__name__
            assert hyphen == "a-b_monitor"
            assert underscore == "a_b_monitor"
            assert hyphen != underscore

    asyncio.run(run())


def test_monitor_branch_with_non_identifier_name_invokes_over_run_tool():
    # The name-only test above proves a branch KEEPS its raw non-identifier name;
    # this proves such a branch RUNS. ``run_tool`` builds a makefun validation
    # wrapper named after the resolved branch's ``__name__``, so a hyphenated or
    # leading-digit branch name (``my-tool_monitor`` / ``2fa_monitor``) must be
    # normalized before makefun emits its ``def`` — an unguarded name compiles a
    # ``def my-tool_monitor(...)`` and raises a SyntaxError at first invocation.
    manifest = Manifest.model_validate(
        {
            "extensions_modules": [_BUILTIN_MODULE],
            "tools": [
                {
                    "title": "fxh",
                    "module": "tests.extensions._fixtures.tools_hyphen",
                    "include": ["my-tool", "2fa"],
                    "extensions": {"my-tool": [["monitor"]], "2fa": [["monitor"]]},
                }
            ],
        }
    )

    async def run() -> tuple[str, str]:
        async with app.app_context(manifest):
            tools = await app.tools.get_tools()
            assert {"my-tool_monitor", "2fa_monitor"} <= set(tools)
            hyphen = await app.tools.run_tool("my-tool_monitor", {"text": "hi"})
            leading_digit = await app.tools.run_tool("2fa_monitor", {"text": "yo"})
            return hyphen, leading_digit

    hyphen, leading_digit = asyncio.run(run())
    assert hyphen == "hi"
    assert leading_digit == "yo"


def test_monitor_is_config_agnostic_and_rejects_config():
    # monitor takes no author config: it is a config-agnostic three-argument factory,
    # so ``factory_accepts_config`` is False and binding a non-empty config to it
    # raises loudly at the apply site (no silent drop).
    from tai42_skeleton.extensions.builtin.monitor import monitor
    from tai42_skeleton.extensions.registry import factory_accepts_config

    assert factory_accepts_config(monitor) is False

    manifest = Manifest.model_validate(
        {
            "extensions_modules": [_BUILTIN_MODULE],
            "tools": [
                {
                    "title": "fxm",
                    "module": "tests.extensions._fixtures.tools_external",
                    "include": ["make_signature"],
                    "extensions": {"make_signature": [[{"name": "monitor", "config": {"anything": 1}}]]},
                }
            ],
        }
    )

    async def run() -> None:
        async with app.app_context(manifest):
            pass  # pragma: no cover — start() aborts before the body runs

    with pytest.raises(CorePluginBootError, match="does not accept config"):
        asyncio.run(run())


def test_monitor_binds_as_wrapper_branch_at_apply_site():
    # A clean bind through the real apply site proves the WRAPPER schema rule is
    # satisfied — a schema change would raise ``ValidationError`` here.
    async def run() -> None:
        async with app.app_context(_manifest("shout", "monitor")):
            tools = await app.tools.get_tools()
            assert {"shout", "shout_monitor"} <= set(tools)

    asyncio.run(run())


# --- span emission ------------------------------------------------------------


def test_monitor_emits_span_with_name_kind_and_output():
    backend = RecordingMonitoring()
    init_monitoring(backend)

    async def run() -> str:
        async with app.app_context(_manifest("shout", "monitor")):
            return await app.tools.run_tool("shout_monitor", {"text": "hi"})

    result = asyncio.run(run())

    assert result == "hi"
    assert len(backend.writer.spans) == 1
    span = backend.writer.spans[0]
    assert span["name"] == "shout"
    assert span["kind"] is SpanKind.TOOL
    captured = span["input"]
    assert "hi" in captured["args"] or captured["kwargs"].get("text") == "hi"
    updates = span["span"].updates
    assert any(u["output"] == "hi" for u in updates)
    # The happy path never escalates the level.
    assert not any(u["level"] is MonitoringLevel.ERROR for u in updates)


def test_monitor_hands_the_writer_raw_secrets_and_the_writer_records_the_placeholder(
    otel_monitoring: OtelSpanCapture,
):
    # The caller never masks: the raw SecretValue reaches the writer, and the writer
    # (the kit's OpenTelemetry writer here) records the placeholder, never the value.
    writer, exporter = otel_monitoring

    asyncio.run(_run_secret_roundtrip_monitored())
    writer.flush()
    (record,) = exporter.get_finished_spans()
    attributes = dict(record.attributes or {})
    assert orjson.loads(str(attributes["gen_ai.tool.call.arguments"]))["kwargs"] == {"payload": "[secret]"}
    assert orjson.loads(str(attributes["gen_ai.tool.call.result"])) == {"echo": "[secret]", "token": "[secret]"}
    text = repr(attributes)
    assert "in-secret" not in text
    assert "tok-4242-xyzzy" not in text


def test_monitor_passes_the_raw_secret_to_the_writer():
    backend = RecordingMonitoring()
    init_monitoring(backend)

    asyncio.run(_run_secret_roundtrip_monitored())
    (span,) = backend.writer.spans
    assert isinstance(span["input"]["kwargs"]["payload"], SecretValue)


def test_monitor_records_only_the_caller_supplied_arguments_as_its_span_input(otel_monitoring: OtelSpanCapture):
    # A branch over a synthesized signature (an agent's run tool) hands the wrapper every
    # optional parameter the caller left out as the omitted-value marker; the span input holds
    # only what the caller supplied, so the writer encodes it cleanly.
    writer, exporter = otel_monitoring
    manifest = Manifest.model_validate(
        {
            "extensions_modules": [_BUILTIN_MODULE],
            "tools": [
                {
                    "title": "fxt",
                    "module": "tests.app._fixtures.extended_tools",
                    "include": ["shout"],
                    "extensions": {"echo_fields": [["monitor"]]},
                }
            ],
            "agents": [{"title": "agents", "module": "tests.agent._fixtures", "include": ["echo_fields"]}],
        }
    )

    async def run() -> str:
        async with app.app_context(manifest):
            return await app.tools.run_tool("echo_fields_monitor", {"text": "hi"})

    assert asyncio.run(run()) == "text"
    writer.flush()
    (record,) = exporter.get_finished_spans()
    arguments = orjson.loads(str(dict(record.attributes or {})["gen_ai.tool.call.arguments"]))
    assert arguments == {"args": [], "kwargs": {"text": "hi"}}
    assert writer.export_health().records_failed == 0


def test_monitor_suppresses_span_when_a_trace_is_active():
    backend = RecordingMonitoring()
    backend.writer.active_trace_id = "trace-1"
    init_monitoring(backend)

    async def run() -> str:
        async with app.app_context(_manifest("shout", "monitor")):
            return await app.tools.run_tool("shout_monitor", {"text": "hi"})

    result = asyncio.run(run())

    # Tool still runs; no standalone span is opened while a trace owns the call.
    assert result == "hi"
    assert backend.writer.spans == []


def test_monitor_marks_error_level_and_reraises():
    backend = RecordingMonitoring()
    init_monitoring(backend)

    async def run() -> None:
        async with app.app_context(_manifest("boom", "monitor", tool_module="tests.extensions._fixtures.tools_boom")):
            with pytest.raises(RuntimeError, match="kaboom"):
                await app.tools.run_tool("boom_monitor", {})

    asyncio.run(run())

    assert len(backend.writer.spans) == 1
    updates = backend.writer.spans[0]["span"].updates
    assert any(u["level"] is MonitoringLevel.ERROR for u in updates)
    assert any(u["status_message"] == "kaboom" for u in updates)


# --- fake conformance ---------------------------------------------------------


def test_recording_fake_conforms_to_monitoring_protocol():
    # The recording fake satisfies the contract ``Monitoring`` protocol
    # (``runtime_checkable`` checks member presence, not signatures).
    backend = RecordingMonitoring()
    assert isinstance(backend, Monitoring)
    # ``record_span`` needs explicit times; the fake inherits the no-op form.
    now = datetime.now()
    backend.writer.record_span(
        name="x",
        kind=SpanKind.TOOL,
        start=now,
        end=now,
        trace_context=TraceContext(trace_id="t", parent_span_id="s"),
    )
