"""The calls a run's tools make, recorded on the run's row through the real ``run_tool``.

Each nested dispatch is one entry of the row's ``calls``, flat at every depth, in the order they ended: the tool's
name, its arguments' digest, its result or its error, its attempts, its cost and its connection, and the engine's id
of the call where a model made it. What a nested call used still counts on the row.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastmcp.tools.base import ToolResult
from fastmcp.utilities.types import Image
from pydantic import BaseModel
from tai42_contract.connectors.models import ResolvedConnection
from tai42_contract.errors import ErrorKind, FailedCallResultError
from tai42_contract.interactions import SuspendedInteraction
from tai42_contract.monitoring import TokenUsage
from tai42_contract.secrets import SecretText, SecretValue, unwrap_secrets
from tai42_contract.tools import ClientToolError, ToolRetryPolicy, report_dispatch_usage
from tai42_kit.monitoring import RunTraceRoot, open_run_trace
from tai42_kit.time_testing import park_until_first_done, wait_reached

from tai42_skeleton.exceptions.exceptions import TurnTimeoutError
from tai42_skeleton.runs import chokepoint
from tai42_skeleton.runs.connections_used import note_connection_used
from tai42_skeleton.runs.nested_calls import entry_json, nested_call_entry
from tai42_skeleton.runs.recorded_values import RowJson, json_value
from tai42_skeleton.settings.turn import TurnSettings
from tai42_skeleton.tools import run_value
from tai42_skeleton.tools import turn_budget as turn_budget_module
from tai42_skeleton.tools.binding import dispatch as dispatch_module
from tai42_skeleton.tools.binding.errors import UnknownToolError
from tai42_skeleton.tools.run_value import ToolResultEncodingError

from .._fakes.mcp_call import edge_call
from .._fakes.run_index_store import RecordingRunIndexStore, install_run_index_store
from .._fakes.scripted_chat import answer, call
from .._textless_errors import textless_errors
from ..operations.model_call._rig import RigStores, bind_rig_stores, on_the_platform
from ..sessions.conftest import resolved_connection

pytestmark = pytest.mark.usefixtures(
    "door_context", "preset_use_admitted", "every_preset_has_an_owner", "preset_manager_restored"
)

_ANSWERED = {"attempt": 1, "outcome": "success"}

#: What the entry holds of each tool's result: a media object, a ``ToolResult`` and a secret in the body's return.
_RESULTS = {
    "picture": {"type": "image", "data": "cG5n", "mimeType": "image/png", "annotations": None, "_meta": None},
    "answered_whole": {"held": 1},
    "take": {"token": "[secret]"},
}


class _Live:
    """An object no JSON encoder renders."""

    def __str__(self) -> str:
        return "a live object"


class _Made(BaseModel):
    size: int


@dataclass
class _Platform:
    """The platform's app, the runs index its rows are written to and the model call's stores."""

    app: Any
    runs: RecordingRunIndexStore
    stores: RigStores
    hanging: asyncio.Event = field(default_factory=asyncio.Event)

    @property
    def terminal(self) -> dict[str, Any]:
        """The one row's end."""
        assert len(self.runs.starts) == 1
        [terminal] = self.runs.terminals
        return terminal

    @property
    def calls(self) -> list[dict[str, Any]]:
        return self.terminal["calls"]


def _digest(arguments: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(arguments, sort_keys=True).encode()).hexdigest()


def _connection(connection_id: str) -> ResolvedConnection:
    return resolved_connection(shared=False).model_copy(update={"id": connection_id})


@pytest.fixture
async def platform(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Platform]:
    """The platform serving tools that call tools."""
    stores = RigStores()
    bind_rig_stores(monkeypatch, stores)
    runs = install_run_index_store(monkeypatch, RecordingRunIndexStore())
    async with on_the_platform(monkeypatch) as app:
        served = _Platform(app, runs, stores)
        run_tool = app.tools.run_tool

        @app.tools.tool(force=True)
        async def echo(payload: Any = None) -> Any:
            """Answer the payload."""
            return payload

        @app.tools.tool(force=True)
        async def relay(tool: str, arguments: dict[str, Any] | None = None) -> Any:
            """Call a tool."""
            return await run_tool(tool, arguments or {})

        @app.tools.tool(force=True)
        async def batch(payloads: list[str]) -> list[Any]:
            """Call ``echo`` once per payload, all at once."""
            return await asyncio.gather(*(run_tool("echo", {"payload": payload}) for payload in payloads))

        @app.tools.tool(force=True)
        async def recover(tool: str) -> str:
            """Call a tool and answer its failure."""
            try:
                return await run_tool(tool, {})
            except Exception as exc:
                return f"recovered: {exc}"

        @app.tools.tool(force=True)
        async def broken() -> str:
            """Report a model call's usage and a connection, then fail."""
            report_dispatch_usage(TokenUsage(input_tokens=2, cost_usd=0.5))
            note_connection_used(_connection("conn-broken"))
            raise RuntimeError("it broke")

        @app.tools.tool(force=True)
        async def costed(tool: str | None = None) -> str:
            """Report a model call's usage and a connection, after calling a tool where one is named."""
            if tool is not None:
                await run_tool(tool, {})
            report_dispatch_usage(TokenUsage(input_tokens=10, output_tokens=4, cost_usd=0.25))
            note_connection_used(_connection(f"conn-over-{tool}"))
            return "costed"

        @app.tools.tool(force=True)
        async def hand_over(kind: str) -> str:
            """Call ``take`` with an argument no plain JSON holds."""
            await run_tool("take", {"given": SecretValue("s3cr3t") if kind == "secret" else _Live()})
            return "handed over"

        @app.tools.tool(force=True)
        async def take(given: Any) -> Any:
            """Answer a secret."""
            return {"token": SecretValue("0ther-s3cr3t")}

        @app.tools.tool(force=True)
        async def seal(name: str, value: SecretText) -> int:
            """Answer the length of a value held secret."""
            assert isinstance(value, str)
            return len(value)

        @app.tools.tool(force=True)
        async def picture() -> Image:
            """Answer a picture."""
            return Image(data=b"png", format="png")

        @app.tools.tool(force=True)
        async def answered_whole() -> ToolResult:
            """Answer a whole tool result."""
            return ToolResult(content=[], structured_content={"held": 1})

        @app.tools.tool(force=True)
        async def hang() -> str:
            """Report a model call's usage and wait until cancelled."""
            report_dispatch_usage(TokenUsage(input_tokens=7))
            served.hanging.set()
            await asyncio.Event().wait()
            return "never"

        @app.tools.tool(force=True, meta={"tai42/pauses": True})
        async def pause() -> SuspendedInteraction:
            """Pause on a question."""
            return SuspendedInteraction(
                interaction_id="q-1",
                expiry_at=datetime(2030, 1, 1, tzinfo=UTC) + timedelta(hours=1),
                resume_owner="resume",
                interaction_ids=["q-1"],
            )

        @app.tools.tool(force=True)
        async def over_mcp(tool: str) -> Any:
            """Call a tool as a client of the platform's own server."""
            return (await edge_call(tool, {"given": 1})).structured_content

        yield served


async def test_a_tool_called_by_a_tool_is_one_entry_of_the_run_s_row(platform: _Platform) -> None:
    assert await platform.app.tools.run_tool("relay", {"tool": "echo", "arguments": {"payload": "hi"}}) == "hi"
    assert platform.calls == [
        {
            "call_id": None,
            "name": "echo",
            "arguments_digest": _digest({"payload": "hi"}),
            "ok": True,
            "result": "hi",
            "attempts": [_ANSWERED],
            "cost_usd": None,
            "connection": None,
        }
    ]


async def test_a_nested_call_s_digest_is_of_the_arguments_as_recorded_and_its_tool_gets_them_as_given(
    platform: _Platform,
) -> None:
    arguments = {"name": "a", "value": "s3cr3t"}
    assert await platform.app.tools.run_tool("relay", {"tool": "seal", "arguments": arguments}) == len("s3cr3t")
    [entry] = platform.calls
    assert entry["arguments_digest"] == _digest({"name": "a", "value": "[secret]"})


async def test_a_run_s_input_holds_a_marked_argument_as_the_placeholder_and_its_tool_gets_it_as_given(
    platform: _Platform, monkeypatch: pytest.MonkeyPatch
) -> None:
    inputs: list[Any] = []

    @contextmanager
    def opened(*, input_: Any) -> Iterator[RunTraceRoot]:
        inputs.append(input_)
        with open_run_trace(input_=input_) as root:
            yield root

    monkeypatch.setattr(chokepoint, "open_run_trace", opened)
    assert await platform.app.tools.run_tool("seal", {"name": "a", "value": "s3cr3t"}) == len("s3cr3t")
    assert [json_value(input_) for input_ in inputs] == [{"name": "a", "value": "[secret]"}]


async def test_a_call_cancelled_while_its_arguments_are_read_for_the_record_is_an_entry(
    platform: _Platform, monkeypatch: pytest.MonkeyPatch
) -> None:
    reading = asyncio.Event()
    binding = platform.app._tool_binding
    read = binding.recorded_arguments

    async def held(key: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if key == "echo":
            reading.set()
            await asyncio.Event().wait()
        return await read(key, arguments)

    monkeypatch.setattr(binding, "recorded_arguments", held)
    running = asyncio.create_task(platform.app.tools.run_tool("relay", {"tool": "echo"}))
    await wait_reached(reading, "the read of the nested call's arguments")
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    [entry] = platform.calls
    assert (entry["name"], entry["arguments_digest"], entry["ok"]) == ("echo", None, False)


async def test_a_nested_call_s_result_is_reduced_by_its_own_dispatch_alone(
    platform: _Platform, monkeypatch: pytest.MonkeyPatch
) -> None:
    reduced: list[Any] = []
    serialize = run_value.serialize_tool_result

    def counted(result: Any, path: str = "$") -> Any:
        reduced.append(result)
        return serialize(result, path)

    monkeypatch.setattr(run_value, "serialize_tool_result", counted)
    await platform.app.tools.run_tool("relay", {"tool": "echo", "arguments": {"payload": {"held": 1}}})
    assert reduced == [{"held": 1}, {"held": 1}], "once for echo's return and once for relay's"
    assert [entry["result"] for entry in platform.calls] == [{"held": 1}]


def test_a_part_held_encoded_goes_into_the_entry_s_json_as_it_is() -> None:
    entry = {"ok": True, "result": RowJson(b'{"held":  [1,2]}'), "error": 'it "broke"'}
    assert entry_json(entry) == b'{"ok": true, "result": {"held":  [1,2]}, "error": "it \\"broke\\""}'


@pytest.mark.parametrize("given", [{}, {"principal": "Carol"}])
def test_an_entry_names_whom_the_call_ran_as_only_where_it_is_given(given: dict[str, str]) -> None:
    entry = nested_call_entry(
        call_id=None, name="echo", arguments_digest=None, outcome={"ok": True}, attempts=[], cost_usd=None,
        connection=None, **given,
    )  # fmt: skip
    assert {name: value for name, value in entry.items() if name == "principal"} == given


async def test_a_tool_that_raises_leaves_its_error_s_text_on_the_run_s_row(platform: _Platform) -> None:
    with pytest.raises(RuntimeError, match="it broke"):
        await platform.app.tools.run_tool("broken", {})
    assert (platform.terminal["outcome"], platform.terminal["error"]) == ("error", "it broke")


@textless_errors
async def test_an_error_that_gives_no_text_reaches_its_caller_and_ends_the_row(
    platform: _Platform, error: Exception
) -> None:
    @platform.app.tools.tool(force=True)
    async def textless() -> str:
        """Fail with an error that gives no text."""
        raise error

    with pytest.raises(type(error)):
        await platform.app.tools.run_tool("relay", {"tool": "textless"})

    name = type(error).__name__
    assert (platform.terminal["outcome"], platform.terminal["error"]) == ("error", name)
    [entry] = platform.calls
    assert (entry["name"], entry["ok"], entry["error"]) == ("textless", False, name)


async def test_a_run_whose_tool_calls_none_records_no_call(platform: _Platform) -> None:
    await platform.app.tools.run_tool("echo", {"payload": "hi"})
    assert platform.calls == []


async def test_every_call_of_a_batch_is_an_entry(platform: _Platform) -> None:
    payloads = [f"p{index}" for index in range(5)]
    assert await platform.app.tools.run_tool("batch", {"payloads": payloads}) == payloads
    assert sorted(entry["result"] for entry in platform.calls) == payloads
    assert {entry["name"] for entry in platform.calls} == {"echo"}


async def test_calls_at_every_depth_are_flat_in_the_order_they_ended_and_the_model_s_carries_its_id(
    platform: _Platform,
) -> None:
    platform.stores.script(
        call("relay", "call-of-the-model", tool="echo", arguments={"payload": "deep"}),
        answer("the answer"),
    )
    asked = {"input": {"text": "go"}, "tools": ["relay"]}
    await platform.app.tools.run_tool("relay", {"tool": "model_call", "arguments": asked})
    assert [(entry["name"], entry["call_id"], entry["ok"]) for entry in platform.calls] == [
        ("echo", None, True),
        ("relay", "call-of-the-model", True),
        ("model_call", None, True),
    ]
    assert [entry["result"] for entry in platform.calls] == ["deep", "deep", "the answer"]


async def test_a_call_of_a_model_call_s_preset_carries_the_model_s_id(platform: _Platform) -> None:
    platform.stores.script(call("say_hi", "call-of-the-preset"), answer("done"))
    preset = {"name": "say_hi", "base_tool": "echo", "fixed_kwargs": {"payload": "hi"}}
    await platform.app.tools.run_tool("model_call", {"input": {"text": "go"}, "presets": [preset]})
    [entry] = platform.calls
    assert (entry["call_id"], entry["name"], entry["result"]) == ("call-of-the-preset", "echo", "hi")
    assert entry["arguments_digest"] == _digest({"payload": "hi"})


async def test_two_calls_of_one_model_answer_each_carry_their_own_id(platform: _Platform) -> None:
    both = [{"id": f"c-{payload}", "name": "echo", "args": {"payload": payload}} for payload in ("one", "two")]
    platform.stores.script(answer(tool_calls=both), answer("done"))
    await platform.app.tools.run_tool("model_call", {"input": {"text": "go"}, "tools": ["echo"]})
    assert {entry["call_id"]: entry["result"] for entry in platform.calls} == {"c-one": "one", "c-two": "two"}


@pytest.mark.parametrize("tool", ["picture", "answered_whole", "take"])
async def test_a_tool_the_model_called_is_recorded_with_the_result_a_tool_calling_it_records(
    platform: _Platform, tool: str
) -> None:
    arguments = {"given": "x"} if tool == "take" else {}
    platform.stores.script(call(tool, "c-1", **arguments), answer("done"))
    await platform.app.tools.run_tool("model_call", {"input": {"text": "go"}, "tools": [tool]})
    [by_the_model] = platform.calls
    platform.runs.starts.clear()
    platform.runs.terminals.clear()
    await platform.app.tools.run_tool("relay", {"tool": tool, "arguments": arguments})
    [by_a_tool] = platform.calls
    assert by_the_model == {**by_a_tool, "call_id": "c-1"}
    assert by_a_tool["result"] == _RESULTS[tool]


async def test_the_row_s_usage_and_connections_hold_what_its_nested_calls_used_and_each_entry_its_own(
    platform: _Platform,
) -> None:
    await platform.app.tools.run_tool("costed", {"tool": "costed"})
    [entry] = platform.calls
    assert entry["cost_usd"] == 0.25
    assert entry["connection"] == {"connection_id": "conn-over-None", "shared": False}
    usage = platform.terminal["usage"]
    assert (usage.input_tokens, usage.output_tokens, usage.cost_usd) == (20, 8, 0.5)
    assert platform.terminal["connections"] == [
        {"connection_id": "conn-over-None", "shared": False},
        {"connection_id": "conn-over-costed", "shared": False},
    ]


async def test_a_call_s_cost_holds_its_own_calls_and_its_connection_is_the_one_it_used_itself(
    platform: _Platform,
) -> None:
    await platform.app.tools.run_tool("relay", {"tool": "relay", "arguments": {"tool": "costed"}})
    inner, outer = platform.calls
    assert (inner["name"], inner["cost_usd"], inner["connection"]["connection_id"]) == (
        "costed",
        0.25,
        "conn-over-None",
    )
    assert (outer["name"], outer["cost_usd"], outer["connection"]) == ("relay", 0.25, None)
    assert platform.terminal["usage"].cost_usd == 0.25


@pytest.mark.parametrize("depth", [1, 2])
async def test_usage_a_call_s_task_reports_after_the_call_ended_is_on_the_row_once_and_not_in_its_entry(
    platform: _Platform, depth: int
) -> None:
    run_tool = platform.app.tools.run_tool
    ended = asyncio.Event()
    tasks: list[asyncio.Task[None]] = []

    async def report_late() -> None:
        await wait_reached(ended, "the run's end")
        report_dispatch_usage(TokenUsage(input_tokens=30, output_tokens=6, cost_usd=0.5))

    @platform.app.tools.tool(force=True)
    async def start_a_report() -> str:
        """Report usage, and start a task that reports more once every call ended."""
        report_dispatch_usage(TokenUsage(input_tokens=10, output_tokens=4, cost_usd=0.25))
        tasks.append(asyncio.create_task(report_late()))
        return "started"

    @platform.app.tools.tool(force=True)
    async def outlast() -> str:
        """Call the tool at its depth, then wait for its task's report."""
        if depth == 1:
            await run_tool("start_a_report", {})
        else:
            await run_tool("relay", {"tool": "start_a_report"})
        ended.set()
        await asyncio.gather(*tasks)
        return "outlasted"

    await run_tool("outlast", {})
    usage = platform.terminal["usage"]
    assert (usage.input_tokens, usage.output_tokens, usage.cost_usd) == (40, 10, 0.75)
    assert [entry["cost_usd"] for entry in platform.calls] == [0.25] * depth


async def test_a_failed_call_is_an_entry_with_its_error_and_what_it_used_stays_on_the_row(platform: _Platform) -> None:
    assert await platform.app.tools.run_tool("recover", {"tool": "broken"}) == "recovered: it broke"
    [entry] = platform.calls
    assert (entry["name"], entry["ok"], entry["error"], entry["cost_usd"]) == ("broken", False, "it broke", 0.5)
    assert "result" not in entry
    assert [attempt["outcome"] for attempt in entry["attempts"]] == ["error"]
    assert entry["connection"] == {"connection_id": "conn-broken", "shared": False}
    usage = platform.terminal["usage"]
    assert (usage.input_tokens, usage.cost_usd) == (2, 0.5)
    assert platform.terminal["connections"] == [entry["connection"]]


async def test_a_failed_call_s_result_raised_for_its_caller_is_an_entry_with_the_failure(platform: _Platform) -> None:
    @platform.app.tools.tool(force=True)
    async def refusing() -> ToolResult:
        """Answer a failed call's result."""
        return ToolResult(content="the relay is down", is_error=True)

    @platform.app.tools.tool(force=True)
    async def asking() -> str:
        """Ask for a failed call's result as a raise, and answer the failure."""
        with pytest.raises(FailedCallResultError) as raised:
            await platform.app.tools.run_tool("refusing", {}, raise_failed_result=True)
        return str(raised.value)

    assert await platform.app.tools.run_tool("asking", {}) == "the relay is down"
    [entry] = platform.calls
    assert (entry["name"], entry["ok"], entry["error"]) == ("refusing", False, "the relay is down")


async def test_a_call_whose_costs_add_up_past_a_float_s_range_answers_and_its_entry_and_row_hold_no_cost(
    platform: _Platform,
) -> None:
    @platform.app.tools.tool(force=True)
    async def overspend() -> str:
        """Report two costs whose sum overflows."""
        report_dispatch_usage(TokenUsage(input_tokens=2, cost_usd=1e308))
        report_dispatch_usage(TokenUsage(input_tokens=2, cost_usd=1e308))
        return "answered"

    assert await platform.app.tools.run_tool("recover", {"tool": "overspend"}) == "answered"
    [entry] = platform.calls
    assert (entry["name"], entry["ok"], entry["result"], entry["cost_usd"]) == ("overspend", True, "answered", None)
    assert platform.runs.outcomes == ["success"]
    usage = platform.terminal["usage"]
    assert (usage.input_tokens, usage.cost_usd) == (4, None)


async def test_a_failed_call_s_error_is_recorded_with_the_characters_the_row_refuses_replaced(
    platform: _Platform,
) -> None:
    @platform.app.tools.tool(force=True)
    async def cut_off() -> str:
        """Fail with a text Postgres refuses."""
        raise RuntimeError("cut\x00off \ud83d")

    with pytest.raises(RuntimeError, match="cut"):
        await platform.app.tools.run_tool("relay", {"tool": "cut_off"})
    [entry] = platform.calls
    assert (entry["name"], entry["ok"], entry["error"]) == ("cut_off", False, "cut\ufffdoff \ufffd")


async def test_a_call_the_tool_gate_refuses_is_an_entry_with_its_refusal(
    platform: _Platform, monkeypatch: pytest.MonkeyPatch
) -> None:
    enforced = dispatch_module.enforce_dispatch_gate

    async def gate(app: Any, key: str) -> None:
        if key == "echo":
            raise PermissionError("echo is out of reach")
        await enforced(app, key)

    monkeypatch.setattr(dispatch_module, "enforce_dispatch_gate", gate)
    assert await platform.app.tools.run_tool("recover", {"tool": "echo"}) == "recovered: echo is out of reach"
    [entry] = platform.calls
    assert (entry["name"], entry["ok"], entry["error"]) == ("echo", False, "echo is out of reach")
    assert entry["attempts"] == []


async def test_a_secret_argument_and_result_are_masked_in_the_entry(platform: _Platform) -> None:
    await platform.app.tools.run_tool("hand_over", {"kind": "secret"})
    [entry] = platform.calls
    assert entry["arguments_digest"] == _digest({"given": "[secret]"})
    assert entry["result"] == {"token": "[secret]"}


async def test_a_live_argument_is_digested_by_its_text(platform: _Platform) -> None:
    await platform.app.tools.run_tool("hand_over", {"kind": "live"})
    [entry] = platform.calls
    assert entry["arguments_digest"] == _digest({"given": "a live object"})


async def test_a_nested_call_over_mcp_records_the_runs_value_its_secret_masked_where_the_client_reads_it(
    platform: _Platform,
) -> None:
    assert await platform.app.tools.run_tool("over_mcp", {"tool": "take"}) == {"token": "0ther-s3cr3t"}
    [entry] = platform.calls
    assert entry["result"] == {"token": "[secret]"}


async def test_a_result_holding_a_nul_is_in_its_entry(platform: _Platform) -> None:
    await platform.app.tools.run_tool("relay", {"tool": "echo", "arguments": {"payload": "cut\x00off"}})
    [entry] = platform.calls
    assert entry["result"] == "cut\x00off"


async def test_a_preset_s_result_is_the_one_its_tool_gives_called_directly_its_secret_wrapped_for_the_caller(
    platform: _Platform,
) -> None:
    @platform.app.tools.tool(force=True)
    async def mixed(payload: int = 0) -> Any:
        """Answer a picture, a secret and a model."""
        return [Image(data=b"png", format="png"), SecretValue("s3cr3t"), _Made(size=payload)]

    await platform.app.preset_manager.register("mixed_preset", "mixed", {"payload": 1}, [], "Mixed, sized 1")
    for tool, arguments in (("mixed", {"payload": 1}), ("mixed_preset", {})):
        answered = await platform.app.tools.run_tool(tool, arguments)
        assert isinstance(answered[1], SecretValue)
        assert unwrap_secrets(answered) == [_RESULTS["picture"], "s3cr3t", {"size": 1}]
        platform.runs.starts.clear()
        platform.runs.terminals.clear()
        await platform.app.tools.run_tool("relay", {"tool": tool, "arguments": arguments})
        [entry] = platform.calls
        assert entry["result"] == [_RESULTS["picture"], "[secret]", {"size": 1}]


async def test_a_preset_whose_tool_s_secret_bearing_return_cannot_be_encoded_ends_as_the_tool_called_directly(
    platform: _Platform,
) -> None:
    runs_of_the_body: list[int] = []
    retries_the_refusal = ToolRetryPolicy(max_attempts=2, idempotent=True, retryable=(ErrorKind.BAD_INPUT,))

    @platform.app.tools.tool(force=True, retry=retries_the_refusal)
    async def unencodable(payload: int = 0) -> Any:
        """Answer a secret beside an object JSON cannot take."""
        runs_of_the_body.append(payload)
        return {"token": SecretValue("s3cr3t"), "live": _Live()}

    await platform.app.preset_manager.register("unencodable_preset", "unencodable", {"payload": 1}, [], "Payload 1")
    for tool, arguments in (("unencodable", {"payload": 1}), ("unencodable_preset", {})):
        refusal = f"tool {tool!r} produced a result that cannot be JSON-encoded at $.live"
        for held in (runs_of_the_body, platform.runs.starts, platform.runs.terminals):
            held.clear()
        with pytest.raises(ToolResultEncodingError) as refused:
            await platform.app.tools.run_tool("relay", {"tool": tool, "arguments": arguments})
        assert str(refused.value) == refusal
        [entry] = platform.calls
        assert (entry["ok"], entry["error"], entry["attempts"]) == (False, refusal, [_ANSWERED])
        assert runs_of_the_body == [1]

        [handle] = await platform.app.tools.get_client_tools([tool])
        with pytest.raises(ClientToolError) as handed:
            await handle.invoke(arguments)
        assert str(handed.value) == refusal
        assert runs_of_the_body == [1, 1]


async def test_an_agent_s_call_of_a_preset_records_the_value_its_output_stage_made(platform: _Platform) -> None:
    @platform.app.tools.tool(force=True)
    async def asks_an_agent_tool() -> Any:
        """Call the preset as an agent engine does."""
        [handle] = await platform.app.tools.get_client_tools(["mapped_preset"])
        return await handle.invoke({})

    fixed = {"payload": {"k": "v"}}
    await platform.app.preset_manager.register("mapped_preset", "echo", fixed, [], "The k of it", output_map=".k")
    assert await platform.app.tools.run_tool("asks_an_agent_tool", {}) == "v"
    [entry] = platform.calls
    assert (entry["name"], entry["result"]) == ("mapped_preset", "v")


async def test_a_call_naming_no_tool_is_an_entry_with_its_name_as_a_failure_s_text_is_recorded(
    platform: _Platform,
) -> None:
    with pytest.raises(UnknownToolError):
        await platform.app.tools.run_tool("relay", {"tool": "cut\x00off \ud83d"})
    assert platform.runs.outcomes == ["error"]
    [entry] = platform.calls
    assert (entry["name"], entry["ok"]) == ("cut\ufffdoff \ufffd", False)


@pytest.mark.parametrize("payload", [10**4400, float("nan")], ids=["an integer past the digits read back", "nan"])
async def test_a_result_the_row_cannot_hold_is_logged_and_left_out_of_its_entry(
    platform: _Platform, caplog: pytest.LogCaptureFixture, payload: Any
) -> None:
    @platform.app.tools.tool(force=True)
    async def measure() -> Any:
        """Answer the payload."""
        return payload

    with caplog.at_level(logging.WARNING, logger="tai42_skeleton.runs"):
        await platform.app.tools.run_tool("relay", {"tool": "measure"})
    assert platform.runs.outcomes == ["success"]
    [entry] = platform.calls
    assert (entry["name"], entry["ok"]) == ("measure", True)
    assert "result" not in entry
    [record] = caplog.records
    assert record.getMessage() == "the result of nested call 'measure' cannot be recorded"


async def test_a_call_that_paused_is_an_entry_holding_its_pause(platform: _Platform) -> None:
    @platform.app.tools.tool(force=True, meta={"tai42/pauses": True})
    async def relay_pause() -> Any:
        """Call the pausing tool."""
        return await platform.app.tools.run_tool("pause", {})

    await platform.app.tools.run_tool("relay_pause", {})
    assert platform.runs.outcomes == ["parked"]
    [entry] = platform.calls
    assert (entry["name"], entry["ok"], entry["result"]["interaction_id"]) == ("pause", True, "q-1")


async def test_an_aborted_run_writes_the_calls_it_made(platform: _Platform) -> None:
    @platform.app.tools.tool(force=True)
    async def echo_then_hang() -> str:
        """Call ``echo``, then ``hang``."""
        await platform.app.tools.run_tool("echo", {"payload": "first"})
        return await platform.app.tools.run_tool("hang", {})

    running = asyncio.create_task(platform.app.tools.run_tool("echo_then_hang", {}))
    await wait_reached(platform.hanging, "the hanging tool")
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert platform.runs.outcomes == ["aborted"]
    assert [(entry["name"], entry["ok"]) for entry in platform.calls] == [("echo", True), ("hang", False)]
    assert platform.calls[1]["error"] == "CancelledError"
    assert platform.terminal["usage"].input_tokens == 7


_SPENT = "turn exceeded the 0.2s turn timeout"
_OVER_A_QUESTION = f"{_SPENT} while waiting on an unanswered question (interaction i-1): "


@pytest.mark.parametrize(
    ("sensitive", "text"),
    [
        (None, _SPENT),
        (False, f"{_OVER_A_QUESTION}what is the code?"),
        (True, f"{_OVER_A_QUESTION}[sensitive question]"),
    ],
    ids=["no question", "a question", "a sensitive question"],
)
async def test_a_call_the_turn_budget_cut_is_an_entry_with_the_error_the_run_s_caller_gets(
    platform: _Platform, monkeypatch: pytest.MonkeyPatch, sensitive: bool | None, text: str
) -> None:
    @platform.app.tools.tool(force=True)
    async def waiting() -> None:
        """Wait until cancelled, on a question where the test asks one."""
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError as exc:
            if sensitive is not None:
                turn_budget_module.mark_parked_question(exc, "i-1", "what is the code?", sensitive)
            raise

    monkeypatch.setattr(turn_budget_module, "turn_settings", lambda: TurnSettings(timeout_seconds=0.2))
    with pytest.raises(TurnTimeoutError) as caught:
        await platform.app.tools.run_tool("relay", {"tool": "waiting"})
    assert str(caught.value) == text
    [entry] = platform.calls
    assert (entry["name"], entry["ok"], entry["error"]) == ("waiting", False, text)
    assert (platform.terminal["outcome"], platform.terminal["error"]) == ("error", text)


async def test_a_call_its_caller_cancelled_within_the_turn_budget_keeps_its_own_text(
    platform: _Platform, monkeypatch: pytest.MonkeyPatch
) -> None:
    @platform.app.tools.tool(force=True)
    async def call_off() -> str:
        """Call ``hang`` and cancel the call."""
        calling = asyncio.create_task(platform.app.tools.run_tool("hang", {}))
        await wait_reached(platform.hanging, "the hanging tool")
        calling.cancel("a sibling failed")
        await park_until_first_done([calling])
        return "called off"

    monkeypatch.setattr(turn_budget_module, "turn_settings", lambda: TurnSettings(timeout_seconds=3600))
    assert await platform.app.tools.run_tool("call_off", {}) == "called off"
    [entry] = platform.calls
    assert (entry["name"], entry["ok"], entry["error"]) == ("hang", False, "a sibling failed")
