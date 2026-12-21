"""A deferred call to a mounted remote tool on real Postgres: what the remote answers decides its save."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from typing import Any

import mcp.types
import pytest
from mcp.shared.exceptions import McpError
from tai42_contract.errors import ClientConnectError
from tai42_contract.states.models import StateContext, SubjectCandidates
from tai42_kit.clients.impl.mcp import FastMCPClient
from tai42_kit.db import apply_migrations

from tai42_skeleton.db.discovery import skeleton_entry
from tai42_skeleton.states.context import state_context
from tai42_skeleton.states.outbox import loud as loud_mod
from tai42_skeleton.states.outbox.apply import run_calls
from tai42_skeleton.states.outbox.metrics import outbox_metrics

from ..._fakes.failing_mcp_client import failing_mcp_client
from ..._fakes.mcp_surface import remove_every_surface_tool
from ..._fakes.remote_mcp_tool import WireClient, served, tool_result
from .conftest import OutboxBed, execute

pytestmark = [
    pytest.mark.integration,
    pytest.mark.usefixtures("process_app_bound", "door_context", "as_the_platform", "access_control_off"),
]

_NO_ARGUMENTS: dict[str, Any] = {"type": "object", "properties": {}}


@pytest.fixture
async def surface(bed: OutboxBed) -> AsyncIterator[None]:
    """The runs index's tables, and the app's server with no tool before and after."""
    await apply_migrations([skeleton_entry()])
    await remove_every_surface_tool()
    yield
    await remove_every_surface_tool()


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
    ctx = StateContext(
        door="api:tools",
        candidates=SubjectCandidates(target_kind="agent", target_name="a", by_kind={"thread": "A"}),
        thread=None,
    )
    async with served(_NO_ARGUMENTS, client) as tool:
        with state_context(ctx):
            row = await bed.enqueue(calls=((tool, {}),))
        await run_calls(bed.svc, row)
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
    "failure",
    [
        McpError(mcp.types.ErrorData(code=408, message="Timed out while waiting for response")),
        ClientConnectError("connection refused"),
    ],
    ids=["the call times out", "the server is unreachable"],
)
async def test_a_remote_call_that_may_pass_on_a_retry_backs_off(
    bed: OutboxBed, surface: None, failure: Exception
) -> None:
    row, _tool = await _run_deferred(bed, failing_mcp_client(failure))
    assert await execute(
        "SELECT status, attempts, next_attempt_at > clock_timestamp() FROM state_outbox WHERE id = %s", (row,)
    ) == [("calls", 1, True)]


async def test_a_remote_tools_answer_finishes_the_save(bed: OutboxBed, surface: None) -> None:
    row, _tool = await _run_deferred(bed, WireClient(tool_result()))
    assert await bed.status(row) is None
