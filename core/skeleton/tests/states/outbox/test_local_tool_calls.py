"""A deferred call to a local tool on real Postgres: what its body returns or raises decides its save."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest
from fastmcp.tools.base import ToolResult
from mcp.types import CallToolResult, TextContent

from tai42_skeleton.app.instance import app
from tai42_skeleton.authz import execution as execution_module
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.states.outbox import loud as loud_mod
from tai42_skeleton.states.outbox.apply import run_calls

from .conftest import OutboxBed, execute, run_deferred

pytestmark = [
    pytest.mark.integration,
    pytest.mark.usefixtures("process_app_bound", "door_context", "as_the_platform", "access_control_off"),
]

_REFUSAL = [TextContent(type="text", text="refused by the tool")]


@pytest.fixture
async def served_app(surface: None, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:
    """The app started with an empty manifest, its failed-save channels silent."""

    async def _silent(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(loud_mod, "notify_failed_save", _silent)
    monkeypatch.setattr(loud_mod, "emit_platform_event", _silent)
    async with app.app_context(Manifest.model_validate({})):
        yield


def _register_a_tool_returning(answer: Any, runs: list[str]) -> str:
    @app.tools.tool(force=True)
    async def answering_probe() -> Any:
        """Answer as the test says."""
        runs.append("run")
        return answer

    return "answering_probe"


@pytest.mark.parametrize(
    "data",
    [
        {"is_error": True, "rows": 3},
        {"isError": "no"},
        {"content": [{"type": "text", "text": "a stored answer"}], "isError": True},
    ],
    ids=["a field of its own", "a field of another type", "a whole result's shape"],
)
async def test_a_tools_own_data_that_reads_like_an_error_finishes_the_save(
    bed: OutboxBed, served_app: None, data: dict[str, Any]
) -> None:
    runs: list[str] = []
    row = await run_deferred(bed, _register_a_tool_returning(data, runs))
    assert runs == ["run"]
    assert await bed.status(row) is None


@pytest.mark.parametrize(
    "answer",
    [CallToolResult(content=list(_REFUSAL), isError=True), ToolResult(content=list(_REFUSAL), is_error=True)],
    ids=["CallToolResult", "ToolResult"],
)
async def test_a_returned_error_result_fails_the_save_with_its_text(
    bed: OutboxBed, served_app: None, answer: CallToolResult | ToolResult
) -> None:
    row = await run_deferred(bed, _register_a_tool_returning(answer, []))
    assert await execute("SELECT status, failed_phase, last_error FROM state_outbox WHERE id = %s", (row,)) == [
        (
            "failed",
            "calls",
            "DeferredCallErrorResultError: tool 'answering_probe' answered an error: refused by the tool",
        )
    ]


def _register_a_tool_raising(failure: Exception | None, runs: list[str]) -> str:
    @app.tools.tool(force=True)
    async def raising_probe() -> None:
        """Act, then fail as the test says."""
        runs.append("run")
        if failure is not None:
            raise failure

    return "raising_probe"


async def _run_again_once_due(bed: OutboxBed, row: int) -> None:
    await execute("UPDATE state_outbox SET next_attempt_at = now() WHERE id = %s", (row,))
    await run_calls(bed.svc, row)


@pytest.mark.parametrize("failure", [TimeoutError("too slow"), ConnectionError("the line dropped")], ids=repr)
async def test_a_tool_that_started_and_failed_is_not_run_again(
    bed: OutboxBed, served_app: None, failure: Exception
) -> None:
    runs: list[str] = []
    row = await run_deferred(bed, _register_a_tool_raising(failure, runs))
    await _run_again_once_due(bed, row)
    assert runs == ["run"]
    assert await execute(
        "SELECT status, failed_phase, attempts, last_error FROM state_outbox WHERE id = %s", (row,)
    ) == [("failed", "calls", 1, f"{type(failure).__name__}: {failure}")]


async def test_a_call_whose_dispatch_failed_before_its_tool_started_is_tried_again(
    bed: OutboxBed, served_app: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _store_down(*_: Any) -> None:
        raise ConnectionError("the store is down")

    runs: list[str] = []
    with monkeypatch.context() as down:
        down.setattr(execution_module, "authorize_bound_dispatch", _store_down)
        row = await run_deferred(bed, _register_a_tool_raising(None, runs))
    assert await execute("SELECT status, attempts, last_error FROM state_outbox WHERE id = %s", (row,)) == [
        ("calls", 1, "ConnectionError: the store is down")
    ]
    assert runs == []
    await _run_again_once_due(bed, row)
    assert runs == ["run"]
    assert await bed.status(row) is None
