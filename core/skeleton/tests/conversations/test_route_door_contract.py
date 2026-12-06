"""The conversation route driving its target through the door contract: a ``start_expr`` yielding null starts
nothing, and the turn is a silent outcome."""

from __future__ import annotations

import pytest

from tai42_skeleton.conversations import turn as turn_module
from tai42_skeleton.conversations.models import DeliveryStatus

from .conftest import (
    FakeChannel,
    FakeManager,
    _settle,
    _store,
    _tool_channel_route,
    _wire,
    _wire_tool,
)

pytestmark = pytest.mark.usefixtures("conversations_env")


async def test_tool_route_start_expr_null_starts_nothing(monkeypatch):
    # a ``start_expr`` yielding null starts no dispatch; the turn is a silent outcome.
    route = _tool_channel_route(start_expr="null")
    _wire(monkeypatch, FakeManager(route), FakeChannel())
    tools = _wire_tool(monkeypatch, lambda kw: "must not run")

    message_id = await turn_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "hi",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    assert tools.calls == []
    record = await _store().get_record(message_id)
    assert record is not None
    assert record.delivery_status is DeliveryStatus.SILENT
