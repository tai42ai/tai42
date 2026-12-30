"""A deferred call to a mounted remote tool on real Postgres: what the remote answers decides its save."""

from __future__ import annotations

import logging
from typing import Any

import mcp.types
import pytest
from mcp.shared.exceptions import McpError
from tai42_contract.errors import ClientConnectError
from tai42_kit.clients.impl.mcp import FastMCPClient

from tai42_skeleton.states.outbox import loud as loud_mod
from tai42_skeleton.states.outbox.metrics import outbox_metrics

from ..._fakes.failing_mcp_client import failing_mcp_client
from ..._fakes.remote_mcp_tool import WireClient, served, tool_result
from .conftest import OutboxBed, execute, run_deferred

pytestmark = [
    pytest.mark.integration,
    pytest.mark.usefixtures("process_app_bound", "door_context", "as_the_platform", "access_control_off"),
]

_NO_ARGUMENTS: dict[str, Any] = {"type": "object", "properties": {}}


@pytest.fixture
def events(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, Any, Any]]:
    """The topic, phase and error kind of every failed-save event emitted."""
    emitted: list[tuple[str, Any, Any]] = []

    async def _emit(topic: str, payload: dict[str, Any], *, failure_desc: str) -> None:
        emitted.append((topic, payload["phase"], payload["error_kind"]))

    monkeypatch.setattr(loud_mod, "emit_platform_event", _emit)
    return emitted


async def _run_deferred(bed: OutboxBed, client: WireClient | FastMCPClient) -> tuple[int, str]:
    """Defer one call to the remote tool ``client`` serves and run it: the save's id and the tool's name."""
    async with served(_NO_ARGUMENTS, client) as tool:
        row = await run_deferred(bed, tool)
    return row, tool


async def test_a_remote_tools_error_result_fails_the_save_on_every_channel(
    bed: OutboxBed,
    surface: None,
    events: list[tuple[str, Any, Any]],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    notices: list[str] = []

    async def _notify(message: str, *, save_id: int, run_id: str | None) -> None:
        notices.append(message)

    monkeypatch.setattr(loud_mod, "notify_failed_save", _notify)
    failed = outbox_metrics().failed.labels("calls")
    applied = outbox_metrics().applied.labels("calls")
    before = (failed._value.get(), applied._value.get())
    client = WireClient(tool_result("refused by the remote", is_error=True))
    with caplog.at_level(logging.ERROR, logger=loud_mod.__name__):
        row, tool = await _run_deferred(bed, client)
    error = f"DeferredCallErrorResultError: tool {tool!r} answered an error: refused by the remote"
    assert await execute(
        "SELECT status, failed_phase, attempts, last_error FROM state_outbox WHERE id = %s", (row,)
    ) == [("failed", "calls", 1, error)]
    assert len(client.sent) == 1
    assert error in caplog.text
    assert [error in notice for notice in notices] == [True]
    assert events == [("states_outbox_save_failed", "calls", "unknown")]
    assert (failed._value.get(), applied._value.get()) == (before[0] + 1, before[1])


async def test_a_remote_call_refused_for_its_arguments_fails_the_save_as_bad_input(
    bed: OutboxBed, surface: None, events: list[tuple[str, Any, Any]]
) -> None:
    refused = McpError(mcp.types.ErrorData(code=mcp.types.INVALID_PARAMS, message="no such argument"))
    row, _tool = await _run_deferred(bed, failing_mcp_client(refused))
    assert await bed.status(row) == "failed"
    assert events == [("states_outbox_save_failed", "calls", "bad_input")]


@pytest.mark.parametrize(
    ("failure", "kind"),
    [
        (McpError(mcp.types.ErrorData(code=408, message="Timed out while waiting for response")), "timed_out"),
        (ClientConnectError("connection refused"), "unavailable"),
    ],
    ids=["the call times out", "the server is unreachable"],
)
async def test_a_remote_call_that_did_not_answer_is_not_sent_again(
    bed: OutboxBed, surface: None, events: list[tuple[str, Any, Any]], failure: Exception, kind: str
) -> None:
    row, _tool = await _run_deferred(bed, failing_mcp_client(failure))
    assert await execute(
        "SELECT status, failed_phase, attempts, next_attempt_at FROM state_outbox WHERE id = %s", (row,)
    ) == [("failed", "calls", 1, None)]
    assert events == [("states_outbox_save_failed", "calls", kind)]


async def test_a_remote_tools_answer_finishes_the_save(bed: OutboxBed, surface: None) -> None:
    row, _tool = await _run_deferred(bed, WireClient(tool_result()))
    assert await bed.status(row) is None


@pytest.mark.parametrize(
    "answer",
    [
        mcp.types.CallToolResult(content=[], structuredContent={"isError": True, "rows": 3}, isError=False),
        tool_result('{"isError": true, "rows": 3}'),
    ],
    ids=["structured", "text"],
)
async def test_a_remote_tools_own_data_that_reads_like_an_error_finishes_the_save(
    bed: OutboxBed, surface: None, answer: mcp.types.CallToolResult
) -> None:
    client = WireClient(answer)
    row, _tool = await _run_deferred(bed, client)
    assert len(client.sent) == 1
    assert await bed.status(row) is None
