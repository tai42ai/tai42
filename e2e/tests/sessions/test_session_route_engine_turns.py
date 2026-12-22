"""An engine-originated turn answers to the record's ``origin``, on the recording channel.

The fake kind's engine, kept running, opens a turn of its own: once the opening message's turn ended on a
route-opened session, at its start on an API-opened one. A route-opened session's engine turn delivers its ask and its
final message to the address the record's ``origin`` names; an API-opened session's, whose ``origin`` is null,
delivers them nowhere.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.api_routes import route_opened_session
from tai42_e2e.channel_recordings import post_channel_message, recording_route, wait_channel_acts
from tai42_e2e.probe_records import decoded_records
from tai42_e2e.session_deadline import SESSION_DEADLINE
from tai42_e2e.session_log import engine_turns, event, events, events_named
from tai42_e2e.session_setup import close, opened, person_key, template
from tai42_e2e.stack import TaiStack
from tai42_e2e.waiting import wait_for_async
from tai42_e2e_fixtures.recording_channel_names import RECORDING_CHANNEL

pytestmark = pytest.mark.needs(
    "kind:versioning",
    "kind:channels:recording",
    "setting:agent-kind:e2e-fake-kind",
    "store:redis",
    "setting:conversations:redis",
)


async def test_an_engine_turn_s_ask_and_final_reach_the_route_opened_session_s_origin(
    session_routes_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = session_routes_stack
    key = person_key(stack, uniq)
    api = key.api(stack.base_url())
    question = uniq("engine-question")
    script = {
        "engine_event": "scheduled-wakeup",
        "engine_event_at": "between_turns",
        "engine_ask": {"question": question},
    }
    agent = await template(api, uniq, keep_running=True, kind_settings=script)
    identity, sender = uniq("line"), uniq("sender")
    name = uniq("route-engine").replace("_", "-")
    async with recording_route(
        api,
        name,
        channel=RECORDING_CHANNEL,
        our_identity=identity,
        target_kind="agent",
        target_name=agent,
        runs_as=key.key_id,
    ) as route:
        await post_channel_message(stack, RECORDING_CHANNEL, our_identity=identity, client_address=sender, text="wake")
        session_id = await route_opened_session(api, route)
        asked = (await event(api, session_id, "ask"))["data"]

        (delivered,) = await wait_channel_acts(stack, sender, "deliver")
        assert (delivered["interaction_id"], delivered["question"]) == (asked["ask_id"], question)
        await api.post(f"/api/interactions/{asked['ask_id']}/answer", json={"answer": "go on"})
        sent = await wait_channel_acts(stack, sender, "notify", count=2)

        origin = (await api.get(f"/api/sessions/{session_id}"))["origin"]
        assert origin == {"record": {"kind": "route", "name": route}, "key": sender}
        assert "engine: scheduled-wakeup" in [act["message"] for act in sent]
        await close(api, session_id)


async def test_an_api_opened_session_s_engine_turn_delivers_nowhere(
    session_routes_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = session_routes_stack
    key = person_key(stack, uniq)
    api = key.api(stack.base_url())
    wakeup = uniq("wakeup")
    agent = await template(api, uniq, keep_running=True, kind_settings={"engine_event": wakeup})
    session_id = await opened(api, agent)

    async def engine_turn_ended() -> bool:
        logged = await events(api, session_id)
        opened_by_engine = {frame["turn"] for frame in engine_turns(logged)}
        return any(frame["event"] == "turn.ended" and frame["turn"] in opened_by_engine for frame in logged)

    await wait_for_async(
        engine_turn_ended, deadline=SESSION_DEADLINE, message=f"{session_id}'s engine turn never ended"
    )

    assert (await api.get(f"/api/sessions/{session_id}"))["origin"] is None
    (final,) = await events_named(api, session_id, "message.final")
    assert final["data"]["text"] == f"engine: {wakeup}"
    channel_keys = [probe_key for probe_key in stack.record_keys() if probe_key.startswith("recording_channel:")]
    messages = [record.get("message") for probe_key in channel_keys for record in decoded_records(stack, probe_key)]
    assert f"engine: {wakeup}" not in messages
    await close(api, session_id)
