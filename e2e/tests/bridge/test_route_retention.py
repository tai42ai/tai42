"""A route's own values over the installation's conversation settings, beside a route that takes the installation's.

* Answer retention: a delivered answer's record and the index of its provider id live by the retention of the route
  that answered, below the installation's or above it, while the receipt flag of every route's message lives by the
  installation's. The lifetimes are read from the stack's Redis.
* The inline wait: the api door holds a request no longer than its route allows, whatever the caller asks for.
* The messages one answer may take: the route's own cap refuses an answer the installation's lets through.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any, cast

import pytest
import redis
from tai42_skeleton.conversations.settings import ConversationsSettings

from tai42_e2e.echo_routes import ECHO_START, ECHO_TOOL
from tai42_e2e.fresh_digits import fresh_digits
from tai42_e2e.route_reply_texts import ERROR_ANSWER_TEXT
from tai42_e2e_waiting import wait_for_async

from ._bridge_support import (
    BridgeHarness,
    answer_record,
    post_twilio_text,
    wait_failed_records,
    wait_record_status,
    wait_send_to,
)

pytestmark = pytest.mark.needs("kind:identity", "probe-tools", "setting:conversations", "setting:seeded-access-control")

# One retention below the installation's 30 days and one above it.
_SHORT_RETENTION_SECONDS = 3600
_LONG_RETENTION_SECONDS = 60 * 86400
# The most a key may have aged between its write and the read of its lifetime.
_READ_WITHIN_SECONDS = 120

# The turn outlasts the route's own wait and ends well inside the one the caller asks for.
_OWN_WAIT_SECONDS = 1
_TURN_SECONDS = 6
_ASKED_WAIT_SECONDS = 25

# Over the 1600 characters one message takes and under twice that.
_TWO_MESSAGES_CHARS = 2000


async def _echo_route(
    bridge: BridgeHarness, uniq: Callable[[str], str], own_settings: dict[str, int | float] | None = None
) -> tuple[str, str]:
    """A route on a twilio number of its own that answers each message with its words; its name and its number."""
    route_name = uniq("own-route").replace("_", "-")
    number = f"+1555{fresh_digits(7)}"
    runs_as = uniq("own-exec")
    await bridge.mint_key(user_id=runs_as, scopes=["e2e-all"])
    await bridge.create_tool_channel_route(
        route_name=route_name,
        tool=ECHO_TOOL,
        runs_as=runs_as,
        channel="twilio",
        our_identity=number,
        start_expr=ECHO_START,
        own_settings=own_settings,
    )
    return route_name, number


async def _delivered_answer(bridge: BridgeHarness, uniq: Callable[[str], str], route_name: str, number: str) -> Any:
    """The record of an answer ``route_name`` gave a new person, once its message is reported delivered."""
    text = uniq("own-kept")
    await post_twilio_text(
        bridge, text, our_identity=number, client=f"+1555{fresh_digits(7)}", port=bridge.stack.port_b
    )

    async def delivered() -> dict[str, Any] | None:
        record = await answer_record(bridge, route_name, text)
        return record if record is not None and record["delivery_status"] == "delivered" else None

    return await wait_for_async(delivered, deadline=30.0, message=f"the answer on {route_name!r} was never delivered")


@pytest.mark.leg("mock", "twilio")
@pytest.mark.needs("kind:channels:twilio", "helper:twilio", "store:redis")
async def test_answers_live_by_their_routes_retention_and_receipt_flags_by_the_installations(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    settings = ConversationsSettings(prefix=bridge.stack.config.env["CONVERSATIONS_PREFIX"])
    installation = settings.answer_retention_ttl_seconds
    assert _SHORT_RETENTION_SECONDS < installation < _LONG_RETENTION_SECONDS

    client = redis.Redis.from_url(bridge.stack.resources.redis_url, decode_responses=True)

    def assert_lives(key: str, seconds: int) -> None:
        left = cast(int, client.ttl(key))
        assert seconds - _READ_WITHIN_SECONDS <= left <= seconds, f"{key!r} has {left} s left, not about {seconds}"

    try:
        for retention in (_SHORT_RETENTION_SECONDS, _LONG_RETENTION_SECONDS):
            route_name, number = await _echo_route(bridge, uniq, {"answer_retention_ttl_seconds": retention})
            record = await _delivered_answer(bridge, uniq, route_name, number)
            ((sid,),) = [part["provider_message_ids"] for part in record["sends"]]
            assert_lives(settings.keyspace.record_key(record["message_id"]), retention)
            assert_lives(settings.keyspace.outbound_index_key("twilio", sid), retention)
            assert_lives(settings.keyspace.receipt_flag_key("twilio", sid), installation)
    finally:
        client.close()


async def test_the_api_door_waits_no_longer_than_the_route_allows(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    caller = bridge.api(token=await bridge.mint_key(user_id=uniq("own-caller"), scopes=["e2e-all"]))

    async def ask(own_settings: dict[str, int | float] | None, expect: int) -> tuple[str, dict[str, Any]]:
        route_name = uniq("own-wait").replace("_", "-")
        runs_as = uniq("own-exec")
        await bridge.mint_key(user_id=runs_as, scopes=["e2e-all"])
        await bridge.create_tool_api_route(
            route_name=route_name,
            tool="e2e_sleep",
            runs_as=runs_as,
            start_expr=f"{{seconds: {_TURN_SECONDS}}}",
            own_settings=own_settings,
        )
        answered = await caller.post(
            f"/api/conversations/{route_name}/messages",
            json={"external_user_id": uniq("own-user"), "text": "ping", "wait_seconds": _ASKED_WAIT_SECONDS},
            expect=expect,
        )
        return route_name, answered

    (own_route, deferred), (_, inline) = await asyncio.gather(
        ask({"sync_wait_max_seconds": _OWN_WAIT_SECONDS}, 202), ask(None, 200)
    )
    assert inline["answer"]["answer"] == "slept"
    assert "answer" not in deferred, deferred
    # The turn the route stopped waiting for still ends, its answer read at the poll door.
    record = await wait_record_status(bridge, own_route, deferred["message_id"], {"delivered"}, deadline=30.0)
    assert record["answer"] == "slept"


@pytest.mark.leg("mock", "twilio")
@pytest.mark.needs("kind:channels:twilio", "helper:twilio")
async def test_an_answer_over_the_routes_own_message_cap_is_refused(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    marker = uniq("own-long")
    text = " ".join([marker] * (_TWO_MESSAGES_CHARS // (len(marker) + 1)))
    capped_route, capped_number = await _echo_route(bridge, uniq, {"max_outbound_chunks": 1})
    _, open_number = await _echo_route(bridge, uniq)
    capped_client, open_client = f"+1555{fresh_digits(7)}", f"+1555{fresh_digits(7)}"
    port = bridge.stack.port_b

    await post_twilio_text(bridge, text, our_identity=open_number, client=open_client, port=port)
    await wait_send_to(bridge.fake_twilio, to=open_client, needle=marker, count=2)

    await post_twilio_text(bridge, text, our_identity=capped_number, client=capped_client, port=port)
    (refused,) = await wait_failed_records(bridge, capped_route)
    assert refused["answer"] == text
    assert refused["sends"] == []
    # The person is told their message failed, and gets no part of the answer.
    (notice,) = await wait_send_to(bridge.fake_twilio, to=capped_client)
    assert notice["body"] == ERROR_ANSWER_TEXT
