"""A span around a call whose failure gives no text: the span is marked with the failure's type, the failure raised."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest
from tai42_contract.monitoring import MonitoringLevel

from tai42_skeleton.channels.send_span import send_span
from tai42_skeleton.extensions.builtin import monitor as monitor_module
from tai42_skeleton.hooks.managers import base_hooks_manager
from tai42_skeleton.tools.adapters.mcp_tool_to_func import _remote_call_span

from .._fakes.no_arguments_input_model import NO_ARGUMENTS_SCHEMA
from .._fakes.recording_monitoring import RecordingMonitoring
from .._textless_errors import textless_errors


def _marked(monitoring: RecordingMonitoring) -> list[tuple[Any, Any]]:
    (span,) = monitoring.writer.spans
    return [(update["level"], update["status_message"]) for update in span["span"].updates]


@textless_errors
def test_a_channel_send(recording_monitoring: RecordingMonitoring, error: Exception) -> None:
    recording_monitoring.writer.active_trace_id = "trace-1"
    with pytest.raises(type(error)) as raised, send_span("sms", recipient="x"):
        raise error
    assert raised.value is error
    assert _marked(recording_monitoring) == [(MonitoringLevel.ERROR, type(error).__name__)]


@textless_errors
def test_a_remote_call(recording_monitoring: RecordingMonitoring, error: Exception) -> None:
    recording_monitoring.writer.active_trace_id = "trace-1"
    with pytest.raises(type(error)) as raised, _remote_call_span("notes", {}, NO_ARGUMENTS_SCHEMA):
        raise error
    assert raised.value is error
    assert _marked(recording_monitoring) == [(MonitoringLevel.ERROR, type(error).__name__)]


@textless_errors
async def test_a_monitored_tool(recording_monitoring: RecordingMonitoring, error: Exception) -> None:
    async def notes() -> str:
        raise error

    with pytest.raises(type(error)) as raised:
        await cast(Any, monitor_module.monitor(notes, "notes", "Notes."))()
    assert raised.value is error
    assert _marked(recording_monitoring) == [(MonitoringLevel.ERROR, type(error).__name__)]


@textless_errors
async def test_a_hook_s_condition(
    recording_monitoring: RecordingMonitoring, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    async def rendered(text: Any) -> str:
        return ".on"

    async def raises(program: str, payload: Any) -> Any:
        raise error

    marked: list[tuple[Any, Any]] = []

    def update_current_span(**update: Any) -> None:
        if "level" in update:
            marked.append((update["level"], update["status_message"]))

    monkeypatch.setattr(recording_monitoring.writer, "update_current_span", update_current_span)
    manager = SimpleNamespace(render_templated_text=rendered)
    monkeypatch.setattr(
        base_hooks_manager, "tai42_app", SimpleNamespace(storage=SimpleNamespace(resource_manager=manager))
    )
    monkeypatch.setattr(base_hooks_manager, "run_jq_first", raises)
    hook = cast(Any, SimpleNamespace(name="h", owner="alice", condition="c"))
    with pytest.raises(type(error)) as raised:
        await base_hooks_manager.BaseHooksManager._condition_holds(hook, {})
    assert raised.value is error
    assert marked == [(MonitoringLevel.ERROR, type(error).__name__)]
