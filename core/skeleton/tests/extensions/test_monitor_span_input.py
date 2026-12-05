"""The ``monitor`` branch records the caller-supplied arguments as its span input.

A branch over a synthesized signature hands the wrapper every optional parameter the caller left
out as the omitted-value marker; the span input holds only what the caller supplied, so the real
OpenTelemetry writer encodes it cleanly and counts no record failure.
"""

from __future__ import annotations

import asyncio

import orjson
import pytest

from tai42_skeleton.app.instance import app
from tai42_skeleton.manifest import Manifest

from .._fakes.mcp_surface import clean_server
from .._fakes.otel_monitoring import OtelSpanCapture

pytestmark = [
    pytest.mark.usefixtures("door_context", "monitoring_registry_cleared", "as_the_platform"),
    pytest.mark.usefixtures(clean_server.__name__),
]


def test_an_agent_run_tools_monitor_branch_records_only_the_supplied_arguments(otel_monitoring: OtelSpanCapture):
    writer, exporter = otel_monitoring
    manifest = Manifest.model_validate(
        {
            "extensions_modules": ["tai42_skeleton.extensions.builtin.monitor"],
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
