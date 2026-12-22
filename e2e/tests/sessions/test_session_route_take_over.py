"""A route-delivered turn whose holder is lost: what reaches the address it answers, on the recording channel.

The fake kind ends its own worker after the final message its script numbers; the test respawns the worker and the
next holder takes the turn up from the log, the engine presenting what the log has not acknowledged. Each reply of the
turn reaches its sender, none missing — a reply sent before the loss is never read as unsent —; a turn's own final
written before the loss reaches the address once; a work's final of that turn goes to no address.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e.api_routes import route_opened_session
from tai42_e2e.channel_recordings import channel_acts, post_channel_message, recording_route
from tai42_e2e.holding_worker import TAKE_OVER_DEADLINE, respawn_after_the_engine_ended_it
from tai42_e2e.session_log import event, events_named
from tai42_e2e.session_setup import close, person_key, template
from tai42_e2e.stack import TaiStack
from tai42_e2e_fixtures.recording_channel_names import RECORDING_CHANNEL

pytestmark = pytest.mark.needs(
    "kind:versioning",
    "kind:channels:recording",
    "setting:agent-kind:e2e-fake-kind",
    "store:redis",
    "setting:conversations:redis",
)


def _sent(stack: TaiStack, address: str) -> list[str]:
    """The messages the channel sent ``address``, in order."""
    return [act["message"] for act in channel_acts(stack, address, "notify")]


async def test_three_replies_with_the_holder_lost_after_the_second_each_reach_the_sender(
    session_routes_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = session_routes_stack
    key = person_key(stack, uniq)
    api = key.api(stack.base_url())
    script = {"replies": 3, "lose_worker_at": "message.final", "lose_worker_after": 2}
    agent = await template(api, uniq, kind_settings=script)
    identity, sender = uniq("line"), uniq("sender")
    name = uniq("route-replies").replace("_", "-")
    async with recording_route(
        api,
        name,
        channel=RECORDING_CHANNEL,
        our_identity=identity,
        target_kind="agent",
        target_name=agent,
        runs_as=key.key_id,
    ) as route:
        await post_channel_message(stack, RECORDING_CHANNEL, our_identity=identity, client_address=sender, text="hi")
        respawn_after_the_engine_ended_it(stack)
        session_id = await route_opened_session(api, route)
        await event(api, session_id, "turn.ended", deadline=TAKE_OVER_DEADLINE)

        replies = ["echo: hi (1/3)", "echo: hi (2/3)", "echo: hi (3/3)"]
        sent = _sent(stack, sender)
        assert [final["data"]["text"] for final in await events_named(api, session_id, "message.final")] == replies
        assert list(dict.fromkeys(sent)) == replies
        assert all(sent.count(reply) <= 2 for reply in replies), sent
        await close(api, session_id)


async def test_a_turn_s_own_final_written_before_the_holder_was_lost_reaches_the_address_once(
    session_routes_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = session_routes_stack
    key = person_key(stack, uniq)
    api = key.api(stack.base_url())
    agent = await template(api, uniq, kind_settings={"lose_worker_at": "message.final"})
    identity, sender = uniq("line"), uniq("sender")
    name = uniq("route-final").replace("_", "-")
    async with recording_route(
        api,
        name,
        channel=RECORDING_CHANNEL,
        our_identity=identity,
        target_kind="agent",
        target_name=agent,
        runs_as=key.key_id,
    ) as route:
        await post_channel_message(stack, RECORDING_CHANNEL, our_identity=identity, client_address=sender, text="hi")
        respawn_after_the_engine_ended_it(stack)
        session_id = await route_opened_session(api, route)
        await event(api, session_id, "turn.ended", deadline=TAKE_OVER_DEADLINE)

        (final,) = await events_named(api, session_id, "message.final")
        assert final["data"]["text"] == "echo: hi"
        assert _sent(stack, sender) == ["echo: hi"]
        await close(api, session_id)


async def test_a_work_s_final_written_before_the_holder_was_lost_goes_to_no_address(
    session_routes_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = session_routes_stack
    key = person_key(stack, uniq)
    api = key.api(stack.base_url())
    script: dict[str, Any] = {
        "background": True,
        "work_final": True,
        "lose_worker_at": "message.final",
        "lose_worker_after": 2,
    }
    agent = await template(api, uniq, kind_settings=script)
    identity, sender = uniq("line"), uniq("sender")
    name = uniq("route-work").replace("_", "-")
    async with recording_route(
        api,
        name,
        channel=RECORDING_CHANNEL,
        our_identity=identity,
        target_kind="agent",
        target_name=agent,
        runs_as=key.key_id,
    ) as route:
        await post_channel_message(stack, RECORDING_CHANNEL, our_identity=identity, client_address=sender, text="one")
        session_id = await route_opened_session(api, route)
        await event(api, session_id, "turn.ended")
        await post_channel_message(stack, RECORDING_CHANNEL, our_identity=identity, client_address=sender, text="two")
        respawn_after_the_engine_ended_it(stack)
        await event(api, session_id, "turn.ended", count=2, deadline=TAKE_OVER_DEADLINE)

        finals = await events_named(api, session_id, "message.final")
        (work_final,) = [final for final in finals if "work_id" in final]
        assert work_final["turn"] == 1
        assert [final["data"]["text"] for final in finals if final is not work_final] == ["echo: one", "echo: two"]
        assert _sent(stack, sender) == ["echo: one", "echo: two"]
        await close(api, session_id)
