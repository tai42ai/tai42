"""What the MCP ``tools/call`` edge answers and records of a call, beside the value every door makes of it."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Any

import pytest
from fastmcp import Client, Context
from fastmcp.exceptions import ToolError
from fastmcp.utilities.types import File, Image
from mcp.types import EmbeddedResource, ImageContent, TextContent
from pydantic_core import to_jsonable_python
from tai42_contract.interactions import RunTerminalFailed
from tai42_contract.secrets import SECRET_PLACEHOLDER, SecretValue
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.app.instance import app
from tai42_skeleton.connectors.store import persistence
from tai42_skeleton.connectors.store.persistence import open_record, sealed_connection
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.runs.recorded_values import row_json

from .._fakes.mcp_surface import clean_server
from .._fakes.recording_monitoring import RecordingMonitoring
from .._fakes.sub_mcp_servers import build_sub_mcp_server
from ..connectors.conftest import CID, TEST_KEK_B64, make_oauth_record

pytestmark = pytest.mark.usefixtures(
    "process_app_bound",
    clean_server.__name__,
    "preset_use_admitted",
    "preset_manager_restored",
    "door_context",
    "as_the_platform",
)


def _serving(body: Callable[[], Awaitable[Any]], *tools: Callable[..., Any]) -> Any:
    """Run ``body`` with the functions ``tools`` served."""

    async def run() -> Any:
        async with app.app_context(Manifest.model_validate({})):
            for tool in tools:
                app.tools.tool(force=True)(tool)
            return await body()

    return asyncio.run(run())


async def _called(server: Any, name: str, arguments: dict[str, Any] | None = None) -> Any:
    async with Client(server) as client:
        return await client.call_tool(name, arguments or {}, raise_on_error=False)


def test_a_name_no_server_serves_is_an_unknown_tool() -> None:
    async def body() -> None:
        result = await _called(app._fast_mcp, "absent")
        assert (result.is_error, result.content[0].text) == (True, "unknown tool: absent")

    _serving(body)


def test_a_mount_runs_the_tools_it_serves_alone(built_sub_mcp_servers: list[Any]) -> None:
    ran: list[str] = []

    async def served() -> str:
        """Answer."""
        ran.append("served")
        return "here"

    async def withheld() -> str:
        """Answer."""
        ran.append("withheld")
        return "never"

    async def body() -> None:
        await build_sub_mcp_server("mount", ["served"])
        [mount] = built_sub_mcp_servers
        assert (await _called(mount, "served")).data == "here"
        refused = await _called(mount, "withheld")
        assert (refused.is_error, refused.content[0].text) == (True, "unknown tool: withheld")

    _serving(body, served, withheld)
    assert ran == ["served"]


def test_a_generators_values_are_the_list_its_schema_says() -> None:
    async def body() -> None:
        listed = await _called(app._fast_mcp, "counting")
        assert (listed.data, listed.content[0].text) == ([1, 2], "[1,2]")

    async def counting() -> list[int]:
        """Answer two numbers."""
        return (number for number in (1, 2))  # pyright: ignore[reportReturnType] - the edge has to turn a generator into the list its tool declares

    _serving(body, counting)


def test_an_answer_its_declared_schema_does_not_carry_is_refused_after_one_run_of_the_body() -> None:
    ran: list[int] = []

    async def mapping() -> dict:
        """Answer a list where an object is declared."""
        ran.append(1)
        return [1]  # pyright: ignore[reportReturnType] - a tool whose answer breaks its own declaration is the case

    async def body() -> None:
        result = await _called(app._fast_mcp, "mapping")
        assert result.is_error is True
        assert result.content[0].text.startswith("Error calling tool 'mapping': structured_content must be a dict")

    _serving(body, mapping)
    assert ran == [1]


def test_a_call_over_an_unreadable_connection_is_logged_with_its_id_and_answered_without_it(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("CONNECTORS_KEK", TEST_KEK_B64)
    reset_all_settings()

    async def sending() -> str:
        """Open the connection the call is made with."""
        connection = sealed_connection(make_oauth_record())
        return open_record(replace(connection, blob=b"\x01" + b"\x00" * 39)).connection_id

    async def body() -> None:
        with caplog.at_level(logging.ERROR, logger="tai42_skeleton"):
            result = await _called(app._fast_mcp, "sending")
        text = result.content[0].text
        assert text.startswith("Error calling tool 'sending': no key of the CONNECTORS_KEK ring opens this blob")
        assert CID not in text

    _serving(body, sending)
    (unreadable,) = [record for record in caplog.records if record.name == persistence.logger.name]
    assert CID in unreadable.getMessage()


@pytest.mark.parametrize("number", [float("nan"), float("inf")], ids=str)
@pytest.mark.parametrize("name", ["mean", "summary"])
def test_a_result_holding_a_number_json_cannot_carry_is_refused_and_its_run_failed(
    runs: Any, name: str, number: float
) -> None:
    async def mean() -> float:
        """Answer the number itself."""
        return number

    async def summary() -> dict:
        """Answer the number deep in an object."""
        return {"columns": [{"mean": number}]}

    async def body() -> None:
        result = await _called(app._fast_mcp, name)
        assert (result.is_error, result.structured_content) == (True, None)
        assert result.content[0].text == (
            f"Error calling tool {name!r}: the result holds a number JSON cannot carry ({number})"
        )

    _serving(body, mean, summary)
    assert runs.outcomes == ["error"]


@pytest.mark.parametrize("number", [float("nan"), float("inf")], ids=str)
def test_a_failed_outcome_holding_a_number_json_cannot_carry_is_refused(number: float) -> None:
    async def failing() -> dict:
        """Fail with an outcome holding the number."""
        raise RunTerminalFailed({"status": "failed", "scores": [number]})

    async def body() -> None:
        result = await _called(app._fast_mcp, "failing")
        assert (result.is_error, result.structured_content) == (True, None)
        assert result.content[0].text == (
            f"Error calling tool 'failing': the failed outcome holds a number JSON cannot carry ({number})"
        )

    _serving(body, failing)


@pytest.mark.parametrize("name", ["listing", "listed_preset"])
def test_a_list_holding_a_media_is_answered_with_its_blocks_and_its_json(name: str) -> None:
    async def listing() -> list:
        """Answer a text, a picture, a file and a secret."""
        return ["hi", Image(data=b"png", format="png"), File(data=b"bin", format="bin"), SecretValue("tok-x")]

    async def body() -> None:
        await app.preset_manager.register("listed_preset", "listing", {}, [], "d")
        result = await _called(app._fast_mcp, name)
        assert result.is_error is False, result.content
        text, picture, file, secret = result.content
        assert (text, secret) == (TextContent(type="text", text="hi"), TextContent(type="text", text="tok-x"))
        assert isinstance(picture, ImageContent)
        assert isinstance(file, EmbeddedResource)
        assert result.data == ["hi", *to_jsonable_python([picture, file]), "tok-x"]
        assert result.structured_content == {"result": result.data}

    _serving(body, listing)


def test_a_list_holding_a_media_where_an_object_is_declared_is_refused() -> None:
    async def picturing() -> dict:
        """Answer a list where an object is declared."""
        return [Image(data=b"png", format="png")]  # pyright: ignore[reportReturnType] - media in a list, where the declared object is refused, is the case

    async def body() -> None:
        result = await _called(app._fast_mcp, "picturing")
        assert result.is_error is True
        assert result.content[0].text.startswith("Error calling tool 'picturing': structured_content must be a dict")

    _serving(body, picturing)


def test_a_secret_is_revealed_to_the_client_and_masked_alone_in_the_runs_record(
    recording_monitoring: RecordingMonitoring, runs: Any
) -> None:
    async def vault() -> dict:
        """Answer a secret beside a plain value."""
        return {"token": SecretValue("tok-x"), "n": 1}

    async def body() -> None:
        assert (await _called(app._fast_mcp, "vault")).structured_content == {"token": "tok-x", "n": 1}

    _serving(body, vault)
    [span] = [span for span in recording_monitoring.writer.spans if span["name"] == "run"]
    [output] = [update["output"] for update in span["span"].updates if update["output"] is not None]
    assert json.loads(row_json(output).encoded) == {"token": SECRET_PLACEHOLDER, "n": 1}


def test_a_call_hands_its_body_its_own_copy_of_a_presets_fixed_values() -> None:
    async def base(fixed: Any = None) -> list[int]:
        """Add to the list it is handed."""
        fixed.append(9)
        return fixed

    async def body() -> None:
        await app.preset_manager.register("fixing", "base", {"fixed": [2]}, [], "d")
        async with Client(app._fast_mcp) as client:
            answers = [(await client.call_tool("fixing", {})).data for _ in range(3)]
            assert answers == [[2, 9]] * 3

    _serving(body, base)


def test_a_body_reads_the_live_requests_context() -> None:
    async def asking(ctx: Context) -> str:
        """Answer the request's id."""
        return ctx.request_id

    async def body() -> None:
        async with Client(app._fast_mcp) as client:
            first, second = [(await client.call_tool("asking", {})).data for _ in range(2)]
            assert first != second

    _serving(body, asking)


def _one_tool_kit() -> Any:
    """A toolkit factory; the refusal comes before it is read."""
    raise AssertionError("a refused toolkit is not read")


@pytest.mark.parametrize("option", [{"timeout": 1.0}, {"run_in_thread": False}], ids=["timeout", "thread"])
def test_an_option_no_run_of_a_tool_reads_is_refused_at_its_registration(option: dict[str, Any]) -> None:
    async def body() -> None:
        def plain() -> str:
            """Answer."""
            return "x"

        with pytest.raises(TypeError, match=next(iter(option))):
            app.tools.tool(force=True, **option)(plain)
        with pytest.raises(TypeError, match=next(iter(option))):
            app.tools.toolkit(**option)(_one_tool_kit)

    _serving(body)


def test_a_tool_errors_words_reach_the_client_as_they_are() -> None:
    async def refusing() -> str:
        """Refuse."""
        raise ToolError("not today")

    async def body() -> None:
        result = await _called(app._fast_mcp, "refusing")
        assert (result.is_error, result.content[0].text) == (True, "not today")

    _serving(body, refusing)
