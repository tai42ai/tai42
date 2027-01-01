"""What a lease of the pooled MCP client tells of a tool call its session was lost on: not run, or possibly run."""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
import pytest
from tai42_contract.errors import ClientDisconnectedError, ClientRequestNotRunError

from tai42_kit.clients.impl.mcp import FastMCPClient
from tai42_kit.loop_bound import release_loop_bound_resources
from tai42_kit.time_testing import poll_until, wait_reached
from tai42_kit.transport import utils as transport_utils

_CONFIG = {"title": "srv", "config": {"url": "http://acme.example/mcp"}}

Answer = Callable[[httpx.Request, dict[str, Any]], Awaitable[httpx.Response]]


def _result(message: dict[str, Any], result: dict[str, Any]) -> httpx.Response:
    return httpx.Response(200, json={"jsonrpc": "2.0", "id": message["id"], "result": result})


def _answered(message: dict[str, Any]) -> httpx.Response:
    return _result(message, {"content": [], "isError": False})


@pytest.fixture
def serve(monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    """Serve MCP over the client's own HTTP stack; the test answers the methods it names."""

    def install(**answers: Answer) -> None:
        async def handle(request: httpx.Request) -> httpx.Response:
            if request.method != "POST":
                return httpx.Response(405)
            message = json.loads(request.content)
            method = message["method"]
            if method == "initialize":
                served = {"name": "srv", "version": "1"}
                version = message["params"]["protocolVersion"]
                return _result(message, {"protocolVersion": version, "capabilities": {}, "serverInfo": served})
            if "id" not in message:
                return httpx.Response(202)
            return await answers[method.replace("/", "_")](request, message)

        def client(headers: Any = None, timeout: Any = None, auth: Any = None, **_: Any) -> httpx.AsyncClient:
            return httpx.AsyncClient(transport=httpx.MockTransport(handle), headers=headers, auth=auth)

        monkeypatch.setattr(transport_utils, "mcp_http_client", client)

    return install


async def _call(tool: str = "act") -> None:
    async with FastMCPClient().current(config=_CONFIG) as client:
        await client.call_tool_mcp(tool, {})


async def _loss(call: Awaitable[None]) -> type[BaseException]:
    try:
        with pytest.raises(ClientDisconnectedError) as raised:
            await call
        return raised.type
    finally:
        await release_loop_bound_resources()


async def _gone(_request: httpx.Request, _message: dict[str, Any]) -> httpx.Response:
    return httpx.Response(404)


async def _refused(request: httpx.Request, _message: dict[str, Any]) -> httpx.Response:
    raise httpx.ConnectError("refused", request=request)


async def _dropped(request: httpx.Request, _message: dict[str, Any]) -> httpx.Response:
    raise httpx.ReadError("dropped", request=request)


async def _unauthorized(_request: httpx.Request, _message: dict[str, Any]) -> httpx.Response:
    return httpx.Response(401)


async def _run(_request: httpx.Request, message: dict[str, Any]) -> httpx.Response:
    return _answered(message)


async def test_a_call_the_server_refuses_for_its_gone_session_was_not_run(serve):
    serve(tools_call=_gone)
    assert await _loss(_call()) is ClientRequestNotRunError


async def test_a_call_whose_connection_is_refused_was_not_run(serve):
    serve(tools_call=_refused)
    assert await _loss(_call()) is ClientRequestNotRunError


async def test_a_call_the_server_refuses_for_its_credential_was_not_run(serve):
    serve(tools_call=_unauthorized)
    assert await _loss(_call()) is ClientRequestNotRunError


async def test_a_call_that_went_out_and_lost_its_answer_may_have_been_run(serve):
    serve(tools_call=_dropped)
    assert await _loss(_call()) is ClientDisconnectedError


@pytest.mark.parametrize(
    "lost", [_gone, _refused, _dropped, _unauthorized], ids=["gone", "refused", "dropped", "unauthorized"]
)
async def test_an_answered_call_whose_tools_listing_is_lost_was_run(serve, lost):
    serve(tools_call=_run, tools_list=lost)
    assert await _loss(_call()) is ClientDisconnectedError


@pytest.mark.parametrize("refusal", [_refused, _unauthorized], ids=["refused", "unauthorized"])
async def test_a_call_that_went_out_is_not_told_as_not_run_by_another_call_s_refusal(serve, refusal):
    out = asyncio.Event()

    async def answer(request: httpx.Request, message: dict[str, Any]) -> httpx.Response:
        if message["params"]["name"] == "late":
            return await refusal(request, message)
        out.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    serve(tools_call=answer)
    first = asyncio.create_task(_call())
    await wait_reached(out, "the first call's send")
    outcomes = await asyncio.gather(first, _call("late"), return_exceptions=True)
    await release_loop_bound_resources()
    assert [type(outcome) for outcome in outcomes] == [ClientDisconnectedError, ClientDisconnectedError]


async def test_a_call_on_a_session_that_already_ended_was_not_run(serve):
    async def fail(_request: httpx.Request, _message: dict[str, Any]) -> httpx.Response:
        return httpx.Response(500)

    serve(tools_call=fail)
    with pytest.raises(httpx.HTTPStatusError):
        await _call()
    assert await _loss(_call()) is ClientRequestNotRunError


@pytest.mark.parametrize(
    "foreign",
    [
        httpx.ConnectError("no request"),
        httpx.ConnectError("another client's", request=httpx.Request("GET", "http://other.example")),
    ],
    ids=["no-request", "another-client"],
)
async def test_a_refused_connection_that_is_not_the_session_s_tells_nothing_of_a_call(serve, foreign):
    async def body() -> None:
        async with FastMCPClient().current(config=_CONFIG):
            raise foreign

    serve()
    assert await _loss(body()) is ClientDisconnectedError


# Answers the handshake, then exits.
_LEAVING_SERVER = """
import json, sys
request = json.loads(sys.stdin.readline())
version = request["params"]["protocolVersion"]
result = {"protocolVersion": version, "capabilities": {}, "serverInfo": {"name": "srv", "version": "1"}}
print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)
sys.stdin.readline()
"""


async def test_a_call_to_a_stdio_server_that_had_already_exited_was_not_run():
    config = {"title": "srv", "config": {"command": sys.executable, "args": ["-c", _LEAVING_SERVER]}}

    async def body() -> None:
        async with FastMCPClient().current(config=config) as client:
            stream = client.session._write_stream
            await poll_until(lambda: stream.statistics().open_send_streams == 0)
            await client.call_tool_mcp("act", {})

    assert await _loss(body()) is ClientRequestNotRunError
