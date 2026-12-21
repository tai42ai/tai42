"""A deferred call to a mounted remote tool on real Postgres: what the remote answers decides its save."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Callable
from typing import Any

import mcp.types
import pytest
from mcp.shared.exceptions import McpError
from tai42_contract.errors import ClientConnectError
from tai42_contract.states.models import StateContext, SubjectCandidates
from tai42_kit.db import apply_migrations

from tai42_skeleton.db.discovery import skeleton_entry
from tai42_skeleton.states.context import state_context
from tai42_skeleton.states.outbox import loud as loud_mod
from tai42_skeleton.states.outbox.apply import run_calls
from tai42_skeleton.states.outbox.metrics import outbox_metrics

from ..._fakes.mcp_surface import remove_every_surface_tool
from ..._fakes.remote_mcp_tool import WireClient, served, tool_result
from .conftest import OutboxBed, execute

pytestmark = [
    pytest.mark.integration,
    pytest.mark.usefixtures("process_app_bound", "door_context", "as_the_platform", "access_control_off"),
]

_NO_ARGUMENTS: dict[str, Any] = {"type": "object", "properties": {}}


class _FailingClient(WireClient):
    """A client whose every remote call raises what ``failure`` makes."""

    def __init__(self, failure: Callable[[], Exception]) -> None:
        super().__init__(tool_result())
        self._failure = failure

    def current(self, *, config: Any) -> Any:
        session = super().current(config=config)

        async def _fail(name: str, arguments: dict[str, Any], meta: Any = None, timeout: Any = None) -> Any:
            self.sent.append(arguments)
            raise self._failure()

        session.call_tool_mcp = _fail
        return session


@pytest.fixture
async def surface(bed: OutboxBed) -> AsyncIterator[None]:
    """The runs index's tables, and the app's server with no tool before and after."""
    await apply_migrations([skeleton_entry()])
    await remove_every_surface_tool()
    yield
    await remove_every_surface_tool()


async def _run_deferred(bed: OutboxBed, client: WireClient) -> tuple[int, str]:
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
    bed: OutboxBed, surface: None, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    notices: list[str] = []
    events: list[tuple[str, Any, Any]] = []

    async def _notify(message: str, *, save_id: int, run_id: str | None) -> None:
        notices.append(message)

    async def _emit(topic: str, payload: dict[str, Any], *, failure_desc: str) -> None:
        events.append((topic, payload["phase"], payload["error_kind"]))

    monkeypatch.setattr(loud_mod, "notify_failed_save", _notify)
    monkeypatch.setattr(loud_mod, "emit_platform_event", _emit)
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


@pytest.mark.parametrize(
    "failure",
    [
        lambda: McpError(mcp.types.ErrorData(code=408, message="Timed out while waiting for response")),
        lambda: ClientConnectError("connection refused"),
    ],
    ids=["the call times out", "the server is unreachable"],
)
async def test_a_remote_call_that_may_pass_on_a_retry_backs_off(
    bed: OutboxBed, surface: None, failure: Callable[[], Exception]
) -> None:
    row, _tool = await _run_deferred(bed, _FailingClient(failure))
    assert await execute(
        "SELECT status, attempts, next_attempt_at > clock_timestamp() FROM state_outbox WHERE id = %s", (row,)
    ) == [("calls", 1, True)]


async def test_a_remote_tools_answer_finishes_the_save(bed: OutboxBed, surface: None) -> None:
    row, _tool = await _run_deferred(bed, WireClient(tool_result()))
    assert await bed.status(row) is None
