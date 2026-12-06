"""The poll-only api door (an ``api:conversations-messages`` route that declares no callback).

An api route MAY omit ``callback_url``: created (no callback secret minted), a sent
message whose turn outruns the sync wait answers ``202 {message_id, thread_id}``, and the
answer is read back at the poll door (``GET .../messages/{message_id}``) once the turn
completes. Its delivery record ends terminal ``delivered`` with NO callback attempt spent
(``attempts == 0``) — nothing is ever POSTed. A route that DOES declare a callback still
requires an absolute https URL: a plain-http callback is refused ``400`` at create.

The route targets the echo tool, whose answer is the message.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from ._bridge_support import BridgeHarness, wait_record_status

pytestmark = pytest.mark.needs("kind:identity", "probe-tools", "setting:conversations")

# A plain-http callback url — refused at create even now that the callback is optional.
_HTTP_CALLBACK = "http://127.0.0.1:9/callback"


async def _poll_only_route(bridge: BridgeHarness, uniq: Callable[[str], str]) -> str:
    """Create an ``api:conversations-messages`` route with NO ``callback_url`` and return its name. Asserts the
    create succeeds and mints no callback secret (the poll-only shape)."""
    route_name = uniq("l28-route").replace("_", "-")
    runs_as = uniq("l28-exec")
    await bridge.mint_key(user_id=runs_as, scopes=["e2e-all"])
    created = await bridge.api().post(
        f"/api/conversations/{route_name}",
        json={
            "door": "api:conversations-messages",
            "target_kind": "tool",
            "target_name": "e2e_echo",
            "runs_as": runs_as,
            "start_expr": {"content": "{payload: .message}"},
        },
    )
    assert created["created"] is True
    # A poll-only api row mints no callback secret (there is no callback to sign).
    assert created["callback_secret"] is None
    return route_name


@pytest.mark.needs("setting:seeded-access-control")
async def test_poll_only_answer_read_at_message_door(bridge: BridgeHarness, uniq: Callable[[str], str]) -> None:
    route_name = await _poll_only_route(bridge, uniq)
    answer = uniq("l28-poll")

    caller_token = await bridge.mint_key(user_id=uniq("l28-caller"), scopes=["e2e-all"])
    # No ``wait_seconds`` (a 0-second wait the turn always outruns): the door answers 202
    # with the ids and no inline answer, and never suppresses a callback (there is none).
    accepted = await bridge.api(token=caller_token).post(
        f"/api/conversations/{route_name}/messages",
        json={"external_user_id": uniq("l28-user"), "text": f"poll {answer}"},
        expect=202,
    )
    message_id = accepted["message_id"]
    assert accepted["thread_id"]
    assert "answer" not in accepted

    # The turn completes and its record lands terminal ``delivered`` — nothing POSTed, so no
    # send attempt is ever spent (a callback delivery would bump ``attempts``).
    record = await wait_record_status(bridge, route_name, message_id, {"delivered"}, deadline=20.0)
    assert record["answer_status"] == "answered"
    assert answer in record["answer"]
    assert record["attempts"] == 0

    # The caller reads the same answer back at the poll door — the sink a route with no
    # callback serves its answer through.
    caller_read = await bridge.api(token=caller_token).get(f"/api/conversations/{route_name}/messages/{message_id}")
    assert answer in caller_read["answer"]
    assert caller_read["delivery_status"] == "delivered"


async def test_http_callback_still_refused(bridge: BridgeHarness, uniq: Callable[[str], str]) -> None:
    route_name = uniq("l28-http").replace("_", "-")
    runs_as = uniq("l28-exec")
    await bridge.mint_key(user_id=runs_as, scopes=["e2e-all"])
    # A declared callback is still held to an absolute https url: a plain-http one is a 400.
    resp = await bridge.api().request_raw(
        "POST",
        f"/api/conversations/{route_name}",
        json={
            "door": "api:conversations-messages",
            "target_kind": "tool",
            "target_name": "e2e_echo",
            "runs_as": runs_as,
            "callback_url": _HTTP_CALLBACK,
        },
    )
    assert resp.status_code == 400, resp.text
