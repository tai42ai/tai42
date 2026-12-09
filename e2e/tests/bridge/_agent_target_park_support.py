"""Shared legs for a conversation AGENT-target route onto the park-capable probe agent.

A web visitor opens a ``target_kind=agent`` route onto ``e2e_park_agent`` and sends a message the
scripted model answers with the async ask, so the agent turn parks silently; the parked
interaction id is read off the probe record the ask writes.
"""

from __future__ import annotations

from collections.abc import Callable

from tai42_e2e import wait_for_async
from tai42_e2e.webchat import WebChatClient

from ._bridge_support import BridgeHarness

# The registered park-capable agent the route targets: a ``tools_agent`` with the async-ask probe
# tools baked in (a conversation agent target is invoked with no tool_names, so a bare tools_agent
# route could never reach a parking tool). Kept in step with ``tai42_e2e_fixtures.park_agent``.
PARK_AGENT = "e2e_park_agent"

# The probe-record key prefix ``e2e_agent_async_ask`` writes its one-per-park record under. The
# parked interaction id is the key's suffix — the id a spec cannot know before the run.
ASK_RECORD_PREFIX = "agent_async_ask:"

# Far enough out that the answer always resolves the park first — the expiry reaper never races
# a leg.
PARK_EXPIRY_SECONDS = 3600


def park_keys(bridge: BridgeHarness) -> set[str]:
    """Every ``e2e_agent_async_ask`` record key currently present."""
    return {key for key in bridge.stack.record_keys() if key.startswith(ASK_RECORD_PREFIX)}


async def open_agent_target_web_visitor(bridge: BridgeHarness, uniq: Callable[[str], str], tag: str) -> WebChatClient:
    """Create a ``target_kind=agent`` web route onto the park-capable probe agent and open its
    chat page as a first-time visitor, returning the door client bound to the minted session."""
    identity = uniq(f"{tag}-site").replace("_", "-")
    route_name = uniq(f"{tag}-route").replace("_", "-")
    execution_key = uniq(f"{tag}-exec")
    await bridge.mint_key(user_id=execution_key, scopes=["e2e-all"])
    await bridge.create_channel_route(
        route_name=route_name,
        agent=PARK_AGENT,
        execution_key=execution_key,
        channel="web",
        our_identity=identity,
    )
    base_url = bridge.stack.origin(bridge.stack.port_b)
    web, page = await WebChatClient.open_page(base_url, identity, store_url=bridge.stack.resources.redis_url)
    assert page.status_code == 200, page.text
    return web


async def park_agent_target_message(bridge: BridgeHarness, web: WebChatClient, marker: str, before: set[str]) -> str:
    """Send ``marker`` into the visitor's conversation, assert the AGENT turn PARKED SILENTLY, and
    return the parked ``interaction_id``.

    The park barrier is the probe tool's own record: the async ask ran, so the turn reached the
    park. For a silent turn (no outbound send, no readable channel id) that side effect is the
    completion barrier the turn otherwise lacks. ``before`` is the key set captured ahead of the
    send, so the ONE new key names THIS park on a stack shared with other specs."""
    sent = await web.send(marker)
    assert sent.status_code == 200, sent.text

    async def fresh() -> str | None:
        new = park_keys(bridge) - before
        assert len(new) <= 1, f"more than one park was raised while this spec ran: {new!r}"
        return next(iter(new)) if new else None

    key = await wait_for_async(fresh, deadline=40.0, message="the agent turn never reached its async park")
    interaction_id = key[len(ASK_RECORD_PREFIX) :]

    # Silent: the parked turn posted nothing back — the inbound message ends the transcript, whatever
    # earlier turns of the same conversation posted before it.
    replayed = await web.frames()
    exchange = [(data["direction"], data["text"]) for event, data in replayed if event == "chat.message"]
    inbound_at = [i for i, (direction, text) in enumerate(exchange) if direction == "in" and marker in text]
    assert len(inbound_at) == 1, f"the parked message must be in the transcript once, saw {exchange!r}"
    assert exchange[inbound_at[0] + 1 :] == [], f"a parked turn must post no reply, saw {exchange!r}"
    return interaction_id
