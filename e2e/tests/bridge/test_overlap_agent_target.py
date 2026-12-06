"""Overlap door: an agent target under ``deliver=all`` hands its session the whole batch as one input.

A route whose ``agent`` target names a template delivers the turn's rendered TEXT to the address's
session, so ``deliver=all`` must hand it the whole turn as one joined text. Three messages inside a
settle window ride ONE input, which the fake kind's turn answers back whole, and the followers are
``merged`` into the lead.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.webchat import WebChatClient

from ._bridge_support import BridgeHarness, open_visitor
from ._overlap_support import joined, reply_matching, send_web

pytestmark = pytest.mark.needs(
    "kind:channels:web",
    "kind:identity",
    "setting:agent-kind:e2e-fake-kind",
    "setting:conversations",
    "setting:seeded-access-control",
    "store:redis",
)

_SETTLE_SECONDS = 2


async def _agent_route(
    bridge: BridgeHarness, uniq: Callable[[str], str], overlap: dict[str, object]
) -> tuple[str, str]:
    identity = uniq("ov-agent-site").replace("_", "-")
    route_name = uniq("ov-agent-route").replace("_", "-")
    exec_key = uniq("ov-agent-exec")
    agent = await bridge.session_target(exec_key)
    await bridge.create_channel_route(
        route_name=route_name,
        agent=agent,
        runs_as=exec_key,
        channel="web",
        our_identity=identity,
        overlap=overlap,
    )
    return route_name, identity


async def test_an_agent_target_receives_the_whole_batch_as_one_joined_turn(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    route_name, identity = await _agent_route(bridge, uniq, {"deliver": "all", "settle_seconds": _SETTLE_SECONDS})
    web: WebChatClient = await open_visitor(bridge, identity)

    t1, t2, t3 = uniq("ov-m1"), uniq("ov-m2"), uniq("ov-m3")
    id1 = await send_web(web, t1)
    id2 = await send_web(web, t2)
    id3 = await send_web(web, t3)

    # The session's one turn answered the batch's joined text back, whole.
    await web.frames(until=reply_matching(joined(t1, t2, t3)), deadline=45.0)

    # The followers were merged into the lead.
    for follower_id in (id2, id3):
        follower = await bridge.get_record(route_name, follower_id)
        assert follower["delivery_status"] == "merged"
        assert follower["successor_id"] == id1
