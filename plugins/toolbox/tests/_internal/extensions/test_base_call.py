"""What the chain and the batch hand the tool they run by name."""

import asyncio
from collections.abc import Iterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from fastmcp.tools import Tool
from tai42_contract.app import tai42_app
from tai42_contract.connectors import ConnectionCredential, ResolvedConnection
from tai42_contract.connectors.call import bound_call_connection

from tai42_toolbox._internal.extensions.base_call import chosen_connection
from tai42_toolbox.extensions.batch import batch
from tai42_toolbox.extensions.chain import chain

from ..._record_frames import FramedInteractions  # noqa: TID252 shared with the extension tests


async def send(text: str) -> str:
    return text


_BATCH_CALL = {"params": [{"text": "a"}, {"text": "b"}]}
_CHAIN_CALL = {"text": "a", "jq_expression": {"content": "{}"}, "next_tool_name": "next"}


def _connection(connection_id: str) -> ResolvedConnection:
    return ResolvedConnection(
        id=connection_id,
        connector_id="acme",
        connector_display_name="Acme",
        way="token",
        kind="form",
        owner="alice",
        shared=False,
        enabled_sub_services=[],
        single=None,
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
        credential_written_at=datetime(2026, 1, 1, tzinfo=UTC),
        credential=ConnectionCredential(),
    )


class _Tools:
    """Serves ``send``, its schema declaring the platform's ``connection`` or not.

    It records each run, and whether it was asked to keep a plain function off the event loop.
    """

    def __init__(self, *, declares: bool) -> None:
        self.runs: list[tuple[str, dict[str, Any]]] = []
        self.offloads: list[bool] = []
        self._send = Tool.from_function(send)
        if declares:
            self._send.parameters["properties"]["connection"] = {"type": "string"}

    async def get_tool(self, key: str) -> Tool:
        assert key == "send"
        return self._send

    async def run_tool(self, key: str, arguments: dict[str, Any], *, offload_sync: bool = False) -> Any:
        self.offloads.append(offload_sync)
        self.runs.append((key, arguments))
        return {}


@pytest.fixture
def serve() -> Iterator[Any]:
    async def render_templated_text(text: Any, locale: str | None = None) -> str:
        return text.content

    def _serve(*, declares: bool) -> _Tools:
        tools = _Tools(declares=declares)
        manager = SimpleNamespace(render_templated_text=render_templated_text)
        storage = SimpleNamespace(resource_manager=manager)
        tai42_app.bind(SimpleNamespace(tools=tools, storage=storage, interactions=FramedInteractions()))
        return tools

    yield _serve
    tai42_app.bind(None)


def _call(factory: Any, call: dict[str, Any], connection: ResolvedConnection | None) -> None:
    async def main() -> None:
        with bound_call_connection(connection):
            await Tool.from_function(factory(send, "send", "desc"), name="variant").run(call)

    asyncio.run(main())


@pytest.mark.parametrize(
    ("factory", "call", "texts"),
    [(batch, _BATCH_CALL, ["a", "b"]), (chain, _CHAIN_CALL, ["a"])],
    ids=["batch", "chain"],
)
def test_the_base_tool_runs_as_the_connection_of_the_variants_call(serve, factory, call, texts):
    tools = serve(declares=True)

    _call(factory, call, _connection("c-2"))

    runs = [arguments for key, arguments in tools.runs if key == "send"]
    assert runs == [{"text": text, "connection": "c-2"} for text in texts]


@pytest.mark.parametrize(("factory", "call"), [(batch, _BATCH_CALL), (chain, _CHAIN_CALL)], ids=["batch", "chain"])
def test_a_base_tool_that_declares_no_connection_is_handed_none(serve, factory, call):
    tools = serve(declares=False)

    _call(factory, call, _connection("c-1"))

    assert all("connection" not in arguments for _, arguments in tools.runs)


@pytest.mark.parametrize(("factory", "call"), [(batch, _BATCH_CALL), (chain, _CHAIN_CALL)], ids=["batch", "chain"])
def test_a_call_with_no_connection_bound_hands_none(serve, factory, call):
    tools = serve(declares=True)

    _call(factory, call, None)

    assert all("connection" not in arguments for _, arguments in tools.runs)


@pytest.mark.parametrize(("factory", "call"), [(batch, _BATCH_CALL), (chain, _CHAIN_CALL)], ids=["batch", "chain"])
def test_each_tool_run_by_name_is_kept_off_the_event_loop(serve, factory, call):
    tools = serve(declares=False)

    _call(factory, call, None)

    assert tools.offloads == [True, True]


def test_a_connection_parameter_of_the_tools_own_is_left_to_the_caller(serve):
    serve(declares=True)

    async def main() -> dict[str, str]:
        with bound_call_connection(_connection("c-1")):
            return await chosen_connection("send", ["text", "connection"])

    assert asyncio.run(main()) == {}
