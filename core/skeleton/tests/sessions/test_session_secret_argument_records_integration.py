"""An agent's call of a tool with an argument its schema marks a secret, on a REAL Postgres and Redis.

The tool gets the value; the session's log, every table of the database, every span and the process log hold none of it.
"""

from __future__ import annotations

import logging

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.secrets import SECRET_PLACEHOLDER, SecretText
from tai42_kit.settings import reset_all_settings

from .._fakes.otel_monitoring import OtelSpanCapture
from .._store_sql import fetch_store_value
from .conftest import SessionWorld

pytestmark = pytest.mark.integration

_TOOL = "record_probe_seal"
_VALUE = "s3cr3t-of-a-session"

#: The tables one of whose rows holds a text.
_TABLES_HOLDING = """
SELECT coalesce(array_agg(tablename::text), '{}') FROM pg_tables
WHERE schemaname NOT IN ('pg_catalog', 'information_schema')
AND position(%s IN query_to_xml(format('SELECT * FROM %%I.%%I', schemaname, tablename), true, false, '')::text) > 0
"""


async def test_no_record_of_a_session_holds_the_value_its_agent_gave_a_tool(
    otel_monitoring: OtelSpanCapture,
    world: SessionWorld,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    got: list[str] = []

    async def seal(name: str, value: SecretText) -> str:
        """Answer the name."""
        got.append(value)
        return name

    monkeypatch.setenv("TAI_AGENTS_DEFAULT_TOOLS", f'["{_TOOL}"]')
    reset_all_settings()
    caplog.set_level(logging.DEBUG)
    tai42_app.tools.tool(seal, name=_TOOL, force=True)
    try:
        session_id = await world.opened()
        world.kind.bridge_calls = [("c-1", _TOOL, {"name": "a", "value": _VALUE})]
        await world.send(session_id, "call")
        await world.until_event(session_id, "turn.ended")
        await world.idle(session_id)
    finally:
        tai42_app.tools.remove_tool(_TOOL)

    assert got == [_VALUE]
    events = await world.events(session_id)
    (made,) = [event.data for event in events if event.event == "bridge.call"]
    assert made["arguments"] == {"name": "a", "value": SECRET_PLACEHOLDER}
    assert [event.event for event in events if _VALUE in repr(event)] == []
    assert await fetch_store_value(_TABLES_HOLDING, (SECRET_PLACEHOLDER,)) != []
    assert await fetch_store_value(_TABLES_HOLDING, (_VALUE,)) == []
    otel_monitoring.writer.flush()
    spans = otel_monitoring.exporter.get_finished_spans()
    assert [span.name for span in spans if _VALUE in span.to_json()] == []
    assert [line.name for line in caplog.records if _VALUE in f"{line.getMessage()} {line.exc_text}"] == []
