"""A pairing message is a turn of its own under every overlap policy.

On a route that gathers messages into one turn it is merged into no turn and ends the gather before
it, so the messages around it run their own turns. On a route that cancels a running turn for a newer
message it cancels none and is cancelled by none. A tool that gives way to a waiting message is told of
no pairing message, and one that gives way to a message behind it is carried by that message's turn.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.probe_records import wait_decoded_records

from ._bridge_support import (
    INVALID_CODE_TEXT,
    LINK_REPLY_PREFIX,
    NOT_LINKED_TEXT,
    BridgeHarness,
    create_web_tool_route,
    open_visitor,
    wait_probe_entries,
    wait_record_status,
)
from ._overlap_support import entry_texts, joined, probe_start_expr, reply_matching, send_web, yield_start_expr

_HOLD_SECONDS = 2.0
_YIELD_WAIT_SECONDS = 5.0

pytestmark = pytest.mark.needs(
    "kind:channels:web",
    "kind:identity",
    "probe-tools",
    "mutable",
    "setting:conversations",
    "setting:seeded-access-control",
    "store:redis",
)


@pytest.mark.parametrize(
    ("pairing", "reply"),
    [("/link", LINK_REPLY_PREFIX), ("/unlink", NOT_LINKED_TEXT), ("LINK-ZZZZZZZZ", INVALID_CODE_TEXT)],
    ids=["link", "unlink", "code"],
)
async def test_a_gather_ends_at_a_pairing_message(
    pairing: str, reply: str, bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    tool = "e2e_overlap_probe"
    await bridge.set_target_config(target_kind="tool", target_name=tool, multichannel=True)
    marker = uniq("pair-gather")
    route_name, identity = await create_web_tool_route(
        bridge,
        uniq,
        "pair-gather",
        tool=tool,
        start_expr=probe_start_expr(marker, hold_seconds=_HOLD_SECONDS),
        overlap={"running": "continue", "deliver": "all"},
    )
    web = await open_visitor(bridge, identity)
    held, before, after = uniq("pair-m1"), uniq("pair-m2"), uniq("pair-m3")

    # All three are accepted while the first turn holds, so only the pairing message keeps the two apart.
    await send_web(web, held)
    await wait_decoded_records(bridge.stack, marker)
    before_id = await send_web(web, before)
    pairing_id = await send_web(web, pairing)
    after_id = await send_web(web, after)

    await web.frames(until=reply_matching(after), deadline=40.0)
    entries = await wait_probe_entries(bridge, marker, 3)
    assert [entry_texts(entry, "messages") for entry in entries] == [[held], [before], [after]]
    assert [entry["message"] for entry in entries] == [held, before, after]

    records = [await bridge.get_record(route_name, message_id) for message_id in (before_id, pairing_id, after_id)]
    assert [record["answer_status"] for record in records] == ["answered"] * 3
    assert [record["successor_id"] for record in records] == [None] * 3
    assert records[1]["answer"].startswith(reply)


async def test_a_pairing_message_cancels_no_running_turn(bridge: BridgeHarness, uniq: Callable[[str], str]) -> None:
    tool = "e2e_overlap_probe"
    await bridge.set_target_config(target_kind="tool", target_name=tool, multichannel=True)
    marker = uniq("pair-cancels")
    route_name, identity = await create_web_tool_route(
        bridge,
        uniq,
        "pair-cancels",
        tool=tool,
        start_expr=probe_start_expr(marker, hold_seconds=_HOLD_SECONDS),
        overlap={"running": "cancel", "deliver": "one"},
    )
    web = await open_visitor(bridge, identity)
    held = uniq("pair-held")

    held_id = await send_web(web, held)
    await wait_decoded_records(bridge.stack, marker)
    await send_web(web, "/link")

    # The pairing turn runs behind the held one, whose reply went out before it.
    await web.frames(until=reply_matching(LINK_REPLY_PREFIX), deadline=40.0)
    record = await bridge.get_record(route_name, held_id)
    assert (record["answer_status"], record["answer"]) == ("answered", held)


async def test_a_newer_message_cancels_the_running_turn_and_not_the_pairing_one_between(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    tool = "e2e_overlap_probe"
    await bridge.set_target_config(target_kind="tool", target_name=tool, multichannel=True)
    marker = uniq("pair-cancelled")
    route_name, identity = await create_web_tool_route(
        bridge,
        uniq,
        "pair-cancelled",
        tool=tool,
        start_expr=probe_start_expr(marker, hold_seconds=_HOLD_SECONDS),
        overlap={"running": "cancel", "deliver": "one"},
    )
    web = await open_visitor(bridge, identity)
    newest = uniq("pair-newest")

    held_id = await send_web(web, uniq("pair-held"))
    await wait_decoded_records(bridge.stack, marker)
    link_id = await send_web(web, "/link")
    newest_id = await send_web(web, newest)

    await web.frames(until=reply_matching(newest), deadline=40.0)
    held = await wait_record_status(bridge, route_name, held_id, {"superseded"})
    assert held["successor_id"] == newest_id
    link = await bridge.get_record(route_name, link_id)
    assert link["answer_status"] == "answered"
    assert link["answer"].startswith(LINK_REPLY_PREFIX)


async def test_a_turn_gives_way_to_no_pairing_message(bridge: BridgeHarness, uniq: Callable[[str], str]) -> None:
    tool = "e2e_overlap_yield"
    await bridge.set_target_config(target_kind="tool", target_name=tool, multichannel=True)
    marker = uniq("pair-yield")
    route_name, identity = await create_web_tool_route(
        bridge,
        uniq,
        "pair-yield",
        tool=tool,
        start_expr=yield_start_expr(marker, wait_seconds=_HOLD_SECONDS),
        overlap={"running": "continue", "deliver": "all"},
    )
    web = await open_visitor(bridge, identity)
    text = uniq("pair-asks")

    message_id = await send_web(web, text)
    await wait_decoded_records(bridge.stack, f"{marker}:entered")
    await send_web(web, "/link")

    await web.frames(until=reply_matching(LINK_REPLY_PREFIX), deadline=40.0)
    (entry,) = await wait_probe_entries(bridge, marker, 1)
    assert entry["pending"] == []
    record = await bridge.get_record(route_name, message_id)
    assert (record["answer_status"], record["answer"]) == ("answered", text)


async def test_a_turn_that_gives_way_to_a_message_behind_a_pairing_one_is_carried_by_it(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    tool = "e2e_overlap_yield"
    await bridge.set_target_config(target_kind="tool", target_name=tool, multichannel=True)
    marker = uniq("pair-carried")
    route_name, identity = await create_web_tool_route(
        bridge,
        uniq,
        "pair-carried",
        tool=tool,
        start_expr=yield_start_expr(marker, wait_seconds=_YIELD_WAIT_SECONDS),
        overlap={"running": "continue", "deliver": "all"},
    )
    web = await open_visitor(bridge, identity)
    first, behind = uniq("pair-first"), uniq("pair-behind")

    first_id = await send_web(web, first)
    await wait_decoded_records(bridge.stack, f"{marker}:entered")
    await send_web(web, "/link")
    behind_id = await send_web(web, behind)

    frames = await web.frames(until=reply_matching(behind), deadline=40.0)
    link_reply, carried = [data["text"] for event, data in frames if reply_matching("")(event, data)]
    assert link_reply.startswith(LINK_REPLY_PREFIX)
    assert carried == joined(first, behind)

    gave_way, carrying = await wait_probe_entries(bridge, marker, 2)
    assert gave_way["pending"] == [behind_id]
    assert entry_texts(carrying, "superseded") == [first]
    record = await wait_record_status(bridge, route_name, first_id, {"superseded"})
    assert record["successor_id"] == behind_id
