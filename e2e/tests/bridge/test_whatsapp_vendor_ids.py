"""A person who withholds their number is a person like any other, under Meta's own id of them.

A send names them in ``recipient`` and never in ``to``, whoever starts it: a notice, a question and the notice that a
content is not supported. What they write lands in the id's conversation and answers the question asked there. Seen by
their number and then by the id alone, they are two conversations until the pairing command joins them. A send Meta
refuses for the id stops with Meta's error.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from typing import Any

import pytest
from tai42_skeleton.utils.tasks import cancel_and_wait

from tai42_e2e.asks import ask_over
from tai42_e2e.channel_stubs import VendorAnswer
from tai42_e2e.echo_routes import ECHO_TOOL, echo_route
from tai42_e2e.fresh_digits import fresh_digits
from tai42_e2e.manifests import BRIDGE_WHATSAPP_PHONE_ID, channel_account_fields
from tai42_e2e.recorded_sends import wait_one_send
from tai42_e2e.route_reply_texts import UNSUPPORTED_TEXT
from tai42_e2e.tool_calls import answer_of, call_as, refusal_text

from ._bridge_support import (
    LINK_REPLY_PREFIX,
    LINKED_TEXT,
    BridgeHarness,
    extract_pair_code,
    post_whatsapp,
    route_thread_id,
)

pytestmark = [
    pytest.mark.needs(
        "kind:channels:whatsapp",
        "kind:identity",
        "probe-tools",
        "helper:whatsapp",
        "setting:conversations",
        "setting:seeded-access-control",
        "topology:replicas",
    ),
    pytest.mark.leg("mock", "whatsapp"),
    pytest.mark.usefixtures("bridge_default_accounts"),
]

_NOTIFYING = pytest.mark.needs("setting:router:notifications", "setting:tool:notify_user")

_REFUSED = "Recipient cannot be messaged by this id"


@pytest.fixture
async def route(bridge: BridgeHarness, uniq: Callable[[str], str]) -> AsyncIterator[str]:
    """The route that answers what reaches the default number with its own words; its name."""
    account = await bridge.connection_id("whatsapp", BRIDGE_WHATSAPP_PHONE_ID)
    async with echo_route(bridge.api(), uniq, channel="whatsapp", connection_id=account) as name:
        yield name


async def _write(bridge: BridgeHarness, text: str, *, user_id: str, wa_id: str | None = None) -> None:
    """Have the person Meta names ``user_id`` write ``text``, their number ``wa_id`` shown where it is given."""
    inbound = bridge.fake_whatsapp.build_inbound(
        app_secret=bridge.whatsapp_secret,
        phone_number_id=BRIDGE_WHATSAPP_PHONE_ID,
        wa_id=wa_id,
        from_user_id=user_id,
        text=text,
    )
    await post_whatsapp(bridge.stack, inbound)


def _addressee(send: dict[str, Any]) -> tuple[str | None, str | None]:
    return send["to"], send["recipient"]


def _user_id() -> str:
    return f"US.{fresh_digits(16)}"


@_NOTIFYING
@pytest.mark.needs("kind:interactions", "setting:tool:ask")
async def test_a_person_known_by_the_id_alone_is_notified_and_answers_a_question_in_one_conversation(
    route: str, bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    user_id = _user_id()
    notice, question, answer = uniq("id-notice"), uniq("id-question"), uniq("id-answer")
    to_them = {"channel": "whatsapp", "recipient": user_id}

    told = await call_as(
        bridge.stack, bridge.root_token, "notify_user", {"message": notice, **to_them}, port=bridge.stack.port_a
    )
    assert "notification sent via 'whatsapp'" in str(answer_of(told))
    assert _addressee(await wait_one_send(bridge.fake_whatsapp, notice)) == (None, user_id)
    await route_thread_id(bridge, route, user_id)

    mcp = bridge.stack.mcp(port=bridge.stack.port_a, auth=bridge.root_token)
    asked = asyncio.create_task(ask_over(mcp, {"question": question, **to_them}))
    try:
        assert _addressee(await wait_one_send(bridge.fake_whatsapp, question)) == (None, user_id)
        await _write(bridge, answer, user_id=user_id)
        assert await asyncio.wait_for(asked, timeout=15.0) == answer
    finally:
        await cancel_and_wait(asked)
    await route_thread_id(bridge, route, user_id)


@pytest.mark.usefixtures("route")
async def test_a_content_that_is_not_supported_is_told_to_the_id(bridge: BridgeHarness) -> None:
    user_id = _user_id()

    await post_whatsapp(
        bridge.stack,
        bridge.fake_whatsapp.build_inbound_error(
            app_secret=bridge.whatsapp_secret,
            phone_number_id=BRIDGE_WHATSAPP_PHONE_ID,
            from_user_id=user_id,
            code=131051,
            title="Message type unknown",
        ),
    )

    assert _addressee(await wait_one_send(bridge.fake_whatsapp, UNSUPPORTED_TEXT)) == (None, user_id)


@pytest.mark.needs("mutable")
async def test_a_person_seen_by_number_and_then_by_the_id_joins_their_two_conversations(
    route: str, bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    await bridge.set_target_config(target_kind="tool", target_name=ECHO_TOOL, multichannel=True)
    fake = bridge.fake_whatsapp
    wa_id, user_id = fresh_digits(13), _user_id()
    shown, withheld = uniq("by-number"), uniq("by-id")

    await _write(bridge, shown, user_id=user_id, wa_id=wa_id)
    assert _addressee(await wait_one_send(fake, shown)) == (wa_id, None)
    await _write(bridge, withheld, user_id=user_id)
    assert _addressee(await wait_one_send(fake, withheld)) == (None, user_id)
    threads = (await bridge.api().get(f"/api/conversations/{route}/threads"))["items"]
    assert sorted(thread["client_address"] for thread in threads) == sorted([wa_id, user_id])

    await _write(bridge, "/link", user_id=user_id, wa_id=wa_id)
    link = await wait_one_send(fake, LINK_REPLY_PREFIX)
    assert _addressee(link) == (wa_id, None)
    await _write(bridge, extract_pair_code(link["body"]), user_id=user_id)
    assert _addressee(await wait_one_send(fake, LINKED_TEXT)) == (None, user_id)


@_NOTIFYING
@pytest.mark.usefixtures("route")
async def test_a_send_meta_refuses_for_the_id_stops_with_metas_error(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    fake, user_id, hello = bridge.fake_whatsapp, _user_id(), uniq("id-hello")
    # A template goes to a person who has written alone.
    await _write(bridge, hello, user_id=user_id)
    await wait_one_send(fake, hello)
    token = channel_account_fields("whatsapp")["access_token"]
    refusal = {"error": {"message": _REFUSED, "type": "OAuthException", "code": 131062}}
    fake.calls.answers["messages", token] = VendorAnswer(refusal, 400)

    text, template = uniq("id-text"), uniq("id-template")
    for kind, marker, content in (
        ("text", text, {}),
        ("template", template, {"template": {"name": template, "language": "en_US"}}),
    ):
        refused = await call_as(
            bridge.stack,
            bridge.root_token,
            "notify_user",
            {"message": marker, "channel": "whatsapp", "recipient": user_id, **content},
            port=bridge.stack.port_a,
        )
        said = f"WhatsApp rejected the {kind} message: HTTP 400: code=131062 type='OAuthException'"
        assert said in refusal_text(refused)
        assert _REFUSED not in refusal_text(refused)
        (tried,) = [call for call in fake.calls.named("messages", token) if marker in json.dumps(call.payload)]
        assert tried.payload["recipient"] == user_id
