"""A plain blocking tool run by an extension that calls tools by name leaves the event loop free."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from fastmcp import Client
from tai42_kit.time_testing import poll_until
from tests.tools._blocking_marks import ENTERED, RELEASED

from tai42_skeleton.app.instance import app
from tai42_skeleton.manifest import Manifest

from .._fakes.mcp_surface import clean_server

pytestmark = pytest.mark.usefixtures(
    "process_app_bound", clean_server.__name__, "door_context", "as_the_platform", "access_control_off"
)

_MANIFEST = {
    "extensions_modules": ["tai42_toolbox.extensions.batch", "tai42_toolbox.extensions.chain"],
    "tools": [
        {
            "title": "blocking",
            "module": "tests.tools._blocking_fixtures",
            "extensions": {"held": [["batch"], ["chain"]], "together": [["batch"]], "passing": [["chain"]]},
        }
    ],
}


def _called(name: str, arguments: dict[str, Any]) -> Any:
    """The value of the tool ``name`` called over MCP, a held body let go from the event loop meanwhile."""

    async def let_go() -> None:
        await poll_until(ENTERED.is_set)
        RELEASED.set()

    async def run() -> Any:
        async with app.app_context(Manifest.model_validate(_MANIFEST)), Client(app._fast_mcp) as client:
            letting_go = asyncio.create_task(let_go())
            result = await client.call_tool(name, arguments)
            letting_go.cancel()
            return result.structured_content

    ENTERED.clear()
    RELEASED.clear()
    return asyncio.run(run())


@pytest.mark.parametrize(
    ("name", "arguments", "answer"),
    [
        ("held_batch", {"params": [{}]}, {"result": [{"released": True}]}),
        ("held_chain", {"jq_expression": {"content": "."}, "next_tool_name": "passing"}, {"released": True}),
        (
            "passing_chain",
            {"released": False, "jq_expression": {"content": "{}"}, "next_tool_name": "held"},
            {"released": True},
        ),
    ],
    ids=["batch", "chain-first", "chain-second"],
)
def test_the_event_loop_goes_on_while_a_plain_tool_blocks(name: str, arguments: dict[str, Any], answer: Any) -> None:
    assert _called(name, arguments) == answer


def test_a_parallel_batch_of_a_plain_blocking_tool_runs_its_items_together() -> None:
    params = [{"n": n} for n in range(4)]
    value = _called("together_batch", {"params": params, "execution_mode": "parallel", "max_concurrent": 4})
    assert value == {"result": [0, 1, 2, 3]}
