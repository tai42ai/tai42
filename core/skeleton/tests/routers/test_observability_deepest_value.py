"""The deepest value a trace records is written by every door that answers with a trace."""

from __future__ import annotations

import itertools
import json
from collections.abc import Callable
from typing import Any

import pytest
from mcp.types import CallToolResult, JSONRPCMessage, JSONRPCResponse
from tai42_contract.monitoring import TIMING_METADATA_KEY, MonitoringObservation, MonitoringTrace
from tai42_kit.monitoring import MonitoringEncodeError, encode_payload
from tai42_kit.monitoring.decode import decode_payload

from tai42_skeleton.operations.adapter import _render_envelope
from tai42_skeleton.routers.observability_views import map_trace, map_trace_outline

from .._nested_values import nested_list


def _deepest_recorded() -> Any:
    """The deepest nested list the monitoring encoder records, as a reader gives it back."""
    recorded = ""
    for levels in itertools.count(1):
        try:
            recorded = encode_payload(nested_list(levels))
        except MonitoringEncodeError:
            break
    return decode_payload(recorded)


def _http_answer(view: dict[str, Any]) -> Any:
    return json.loads(_render_envelope(view))["data"]


def _tool_answer(view: dict[str, Any]) -> Any:
    """The view as the MCP message of a tool whose answer is wrapped, its deepest form."""
    result = CallToolResult(content=[], structuredContent={"result": view}).model_dump(mode="json")
    message = JSONRPCMessage(JSONRPCResponse(jsonrpc="2.0", id=1, result=result)).model_dump_json()
    return json.loads(message)["result"]["structuredContent"]["result"]


@pytest.mark.parametrize("answer", [_http_answer, _tool_answer], ids=["http", "tool"])
@pytest.mark.parametrize("view_of", [map_trace, map_trace_outline], ids=["trace", "outline"])
def test_the_deepest_recorded_value_is_answered(
    view_of: Callable[[MonitoringTrace], dict[str, Any]], answer: Callable[[dict[str, Any]], Any]
) -> None:
    deepest = _deepest_recorded()
    # A promoted metadata key is recorded by itself, so its value lies one level deeper than the metadata's own.
    metadata = {TIMING_METADATA_KEY: deepest, "held": deepest[0]}
    span = MonitoringObservation(id="s1", trace_id="t1", input=deepest, output=deepest, metadata=metadata)
    view = view_of(MonitoringTrace(id="t1", input=deepest, output=deepest, observations=[span]))
    assert answer(view) == view
