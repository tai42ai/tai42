"""The jq library in a route's jq, through the stack.

The module's stack carries the suite's jq library files (``SUITE_JQ_LIBRARY``), installed
once through ``PUT /api/jq-library/files``; each jq program of the stack may call their defs
by name. An api route whose ``start_expr`` calls a library def hands the tool what the def
computes from the turn payload.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable

import pytest

from tai42_e2e.jq_library import SUITE_JQ_LIBRARY, put_jq_library
from tai42_e2e.stack import TaiStack

from ._bridge_support import BridgeHarness, wait_probe_entries

# An https callback with no server behind it — the route's reply maps to null and the caller
# waits inline, so the callback is never dialled.
_UNREACHABLE_CALLBACK = "https://127.0.0.1:9/callback"

pytestmark = pytest.mark.needs(
    "kind:identity", "probe-tools", "setting:conversations", "setting:seeded-access-control", "mutable"
)


@pytest.fixture(scope="module")
def suite_jq_library(bridge_stack: tuple[TaiStack, str]) -> None:
    stack, _ = bridge_stack
    asyncio.run(put_jq_library(stack.api(), SUITE_JQ_LIBRARY))


@pytest.mark.needs("store:redis")
@pytest.mark.usefixtures("suite_jq_library")
async def test_a_route_start_expr_calls_a_library_def(bridge: BridgeHarness, uniq: Callable[[str], str]) -> None:
    probe = uniq("lib-route")
    exec_key = uniq("lib-route-exec")
    await bridge.mint_key(user_id=exec_key, scopes=["e2e-all"])
    caller = await bridge.mint_key(user_id=uniq("lib-route-caller"), scopes=["e2e-all"])
    route_name = uniq("lib-route").replace("_", "-")
    await bridge.create_tool_api_route(
        route_name=route_name,
        tool="e2e_record",
        execution_key=exec_key,
        callback_url=_UNREACHABLE_CALLBACK,
        start_expr=f"{{key: {json.dumps(probe)}, value: (.message | e2e_shout)}}",
        reply_expr="null",
    )

    await bridge.api(token=caller).post(
        f"/api/conversations/{route_name}/messages",
        json={"external_user_id": uniq("lib-route-user"), "text": "ping", "wait_seconds": 20},
        expect=200,
    )

    (entry,) = await wait_probe_entries(bridge, probe, 1)
    assert entry["value"] == "PING!"
