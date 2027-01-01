"""The deepest value a tool answers or fails with is whole at every door, and a deeper one is the refusal naming it."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from mcp.types import JSONRPCMessage, JSONRPCResponse, TextContent
from tai42_contract.interactions import RunTerminalFailed
from tai42_contract.tools import ClientToolError
from tai42_kit.clients.testing import client_ctx_yielding
from tai42_kit.time_testing import WAIT_TIMEOUT_S
from tests.tools._answer_cases import nested_lists
from tests.tools.conftest import client_tool_handle

from tai42_skeleton.app.instance import app
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.operations.tool_runs import doors
from tai42_skeleton.operations.tool_runs.in_flight import _SUPERVISORS
from tai42_skeleton.routers import tool_runs as tool_runs_router
from tai42_skeleton.routers import tools as tools_router
from tai42_skeleton.routers.tool_runs_settings import ToolRunsSettings

from .._fakes.mcp_surface import clean_server
from .._fakes.tool_runs_redis import FakeRedis
from .._fakes.tool_runs_wiring import wire_tool_runs
from .._http_requests import http_request, path_params_request
from .._http_responses import response_data, response_json

pytestmark = pytest.mark.usefixtures(
    "process_app_bound",
    clean_server.__name__,
    "preset_use_admitted",
    "every_preset_has_an_owner",
    "door_context",
    "as_the_platform",
    "preset_manager_restored",
)

_DEEPEST = 251


@pytest.fixture
def _recorded_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    """A background run is admitted and recorded in a store of this test's own."""

    async def admitted(*_: object) -> None:
        return None

    monkeypatch.setenv("TAI_TOOL_RUNS_REDIS_URL", "redis://localhost:6379/0")
    settings = ToolRunsSettings()
    wire_tool_runs(monkeypatch, client_ctx=client_ctx_yielding(FakeRedis()), settings=settings)
    monkeypatch.setattr(doors, "authorize_submitted_tool", admitted)


def _failing_with(outcome: Any) -> Callable[[], Awaitable[Any]]:
    async def deep_job():
        """Fail with ``outcome``."""
        raise RunTerminalFailed(outcome)

    return deep_job


def _answering(value: Any) -> Callable[[], Awaitable[Any]]:
    async def deep_job():
        """Answer ``value``."""
        return value

    return deep_job


def _outcome(levels: int) -> dict[str, Any]:
    """An outcome of ``levels`` containers, itself the first."""
    return {"d": nested_lists(levels - 1)}


def _refusal(place: str) -> str:
    return f"tool 'deep_job' produced a result that cannot be JSON-encoded at {place}"


_RESULT_REFUSED = _refusal("$" + "[0]" * _DEEPEST)
_OUTCOME_REFUSED = _refusal("$.d" + "[0]" * (_DEEPEST - 1))


def _asked(
    door: Callable[[], Awaitable[Any]], tool: Callable[[], Awaitable[Any]], presets: Sequence[tuple[str, str, int]] = ()
) -> Any:
    """What ``door`` answers with ``tool`` served and ``presets`` over it, each a name, a base and its map's levels."""

    async def run() -> Any:
        async with app.app_context(Manifest.model_validate({})):
            app.tools.tool(force=True)(tool)
            for name, base, levels in presets:
                output_map = f"reduce range({levels}) as $i (1; [.])"
                await app.preset_manager.register(name, base, {}, [], "Nest lists.", output_map=output_map)
            return await door()

    return asyncio.run(run())


async def _background() -> dict[str, Any]:
    """The record a background run of the tool reads back as, once it ended."""
    submitted = await tool_runs_router.submit_run(
        http_request("POST", "/api/tool-runs", body=b'{"tool_name": "deep_job"}', after_body="disconnect")
    )
    await asyncio.wait_for(asyncio.gather(*_SUPERVISORS, return_exceptions=True), WAIT_TIMEOUT_S)
    return response_data(await tool_runs_router.get_run(path_params_request(run_id=response_data(submitted)["run_id"])))


async def _http() -> tuple[int, Any]:
    answered = await tools_router.run_tool(
        http_request("POST", "/api/run-tool", body=b'{"tool_name": "deep_job"}', after_body="disconnect")
    )
    return answered.status_code, response_json(answered)


async def _mcp() -> Any:
    async with Client(app._fast_mcp) as client:
        return await client.call_tool_mcp("deep_job", {})


async def _run_tool() -> Any:
    return await app.tools.run_tool("deep_job", {})


async def _handle() -> Any:
    return await (await client_tool_handle("deep_job")).invoke({})


@pytest.mark.usefixtures(_recorded_runs.__name__)
@pytest.mark.parametrize("levels", [252, 254, 960, 9000])
def test_a_deeper_outcome_is_recorded_as_the_refusal(levels: int) -> None:
    record = _asked(_background, _failing_with(_outcome(levels)))
    assert (record["status"], record.get("error")) == ("failed", _OUTCOME_REFUSED)
    assert "outcome" not in record


@pytest.mark.usefixtures(_recorded_runs.__name__)
def test_an_outcome_holding_itself_is_recorded_as_the_refusal() -> None:
    itself: list[Any] = []
    itself.append(itself)
    record = _asked(_background, _failing_with({"d": itself}))
    assert (record["status"], record.get("error")) == ("failed", _OUTCOME_REFUSED)
    assert "outcome" not in record


@pytest.mark.usefixtures(_recorded_runs.__name__)
def test_a_deeper_result_is_recorded_as_the_refusal() -> None:
    record = _asked(_background, _answering(nested_lists(254)))
    assert (record["status"], record.get("error")) == ("failed", _RESULT_REFUSED)
    assert "result" not in record


@pytest.mark.usefixtures(_recorded_runs.__name__)
def test_the_deepest_outcome_and_result_read_back_whole() -> None:
    failed = _asked(_background, _failing_with(_outcome(_DEEPEST)))
    assert (failed["status"], failed["outcome"]) == ("failed", _outcome(_DEEPEST))
    succeeded = _asked(_background, _answering(nested_lists(_DEEPEST)))
    assert (succeeded["status"], succeeded["result"]) == ("succeeded", nested_lists(_DEEPEST))


@pytest.mark.parametrize(
    ("tool", "refusal"),
    [(_answering(nested_lists(254)), _RESULT_REFUSED), (_failing_with(_outcome(960)), _OUTCOME_REFUSED)],
    ids=["result", "outcome"],
)
def test_the_run_tool_route_answers_a_deeper_value_with_the_refusal(
    tool: Callable[[], Awaitable[Any]], refusal: str
) -> None:
    status, body = _asked(_http, tool)
    assert (status, body["error"], body["tool"]) == (502, refusal, "deep_job")


def test_the_run_tool_route_answers_the_deepest_outcome_and_result_whole() -> None:
    assert _asked(_http, _failing_with(_outcome(_DEEPEST)))[1]["outcome"] == _outcome(_DEEPEST)
    assert _asked(_http, _answering(nested_lists(_DEEPEST)))[1]["data"]["result"] == nested_lists(_DEEPEST)


def test_the_mcp_edge_answers_a_deeper_outcome_with_the_refusal() -> None:
    answered = _asked(_mcp, _failing_with(_outcome(254)))
    [told] = answered.content
    assert isinstance(told, TextContent)
    assert (answered.isError, told.text) == (True, _OUTCOME_REFUSED)


def _listing() -> Callable[[], Awaitable[Any]]:
    async def deep_job() -> list:
        """Answer the deepest list, which the wire holds under ``result``."""
        return nested_lists(_DEEPEST)

    return deep_job


@pytest.mark.parametrize(
    ("tool", "member", "value"),
    [
        (_failing_with(_outcome(_DEEPEST)), "outcome", _outcome(_DEEPEST)),
        (_listing(), "result", nested_lists(_DEEPEST)),
    ],
    ids=["outcome", "result"],
)
def test_the_deepest_value_is_whole_in_the_message_an_mcp_server_writes(
    tool: Callable[[], Awaitable[Any]], member: str, value: Any
) -> None:
    answered = _asked(_mcp, tool)
    # The SDK makes a dict of the answer, then writes the message holding it.
    held = answered.model_dump(by_alias=True, mode="json", exclude_none=True)
    message = JSONRPCMessage(JSONRPCResponse(jsonrpc="2.0", id=1, result=held))
    written = json.loads(message.model_dump_json(by_alias=True, exclude_none=True))
    assert written["result"]["structuredContent"][member] == value


async def base_job() -> int:
    """Answer a number, which a preset's output map nests."""
    return 1


def _mapped(door: Callable[[], Awaitable[Any]], levels: int) -> Any:
    """What ``door`` answers for a preset whose output map makes ``levels`` lists."""
    return _asked(door, base_job, [("deep_job", "base_job", levels)])


def _map_refusal(preset: str) -> str:
    return f"preset {preset!r} output map made a result that cannot be JSON-encoded at ${'[0]' * _DEEPEST}"


@pytest.mark.parametrize(("door", "failure"), [(_run_tool, ToolError), (_handle, ClientToolError)])
def test_a_deeper_mapped_value_is_refused_in_process(
    door: Callable[[], Awaitable[Any]], failure: type[Exception]
) -> None:
    with pytest.raises(failure) as refused:
        _mapped(door, 252)
    assert str(refused.value) == _map_refusal("deep_job")


def test_the_run_tool_route_answers_a_deeper_mapped_value_with_the_refusal() -> None:
    status, body = _mapped(_http, 254)
    assert (status, body["error"]) == (500, _map_refusal("deep_job"))


def test_the_mcp_edge_answers_a_deeper_mapped_value_with_the_refusal() -> None:
    answered = _mapped(_mcp, 252)
    [told] = answered.content
    assert isinstance(told, TextContent)
    assert (answered.isError, told.text) == (True, _map_refusal("deep_job"))


@pytest.mark.usefixtures(_recorded_runs.__name__)
def test_a_deeper_mapped_value_is_recorded_as_the_refusal() -> None:
    record = _mapped(_background, 254)
    assert (record["status"], record.get("error")) == ("failed", _map_refusal("deep_job"))
    assert "result" not in record


@pytest.mark.usefixtures(_recorded_runs.__name__)
def test_the_deepest_mapped_value_is_whole_at_every_door() -> None:
    deepest = nested_lists(_DEEPEST)
    assert _mapped(_run_tool, _DEEPEST) == deepest
    assert _mapped(_handle, _DEEPEST) == deepest
    assert _mapped(_http, _DEEPEST)[1]["data"]["result"] == deepest
    [told] = _mapped(_mcp, _DEEPEST).content
    assert isinstance(told, TextContent)
    assert json.loads(told.text) == deepest
    assert _mapped(_background, _DEEPEST)["result"] == deepest


def test_a_deeper_value_an_inner_presets_map_makes_is_refused_naming_that_preset() -> None:
    with pytest.raises(ToolError) as refused:
        _asked(_run_tool, base_job, [("inner_job", "base_job", 252), ("deep_job", "inner_job", 1)])
    assert str(refused.value) == _map_refusal("inner_job")
