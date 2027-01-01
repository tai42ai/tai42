"""The platform's fixed replies are drawn in the conversation's language.

A route words its fixed replies per language. The text a participant reads is the first one held of: the
language the run last stated for the conversation, the person's stored one, the message's own hint, the
route's; with none of them held, the built-in English. A stored text follows the same order where the tool
that renders it hands the languages on.

Driven over the media-bridge stack: a signed webhook of content the channel cannot take reads the route's
``rejected_unsupported_type``, and a WhatsApp form sent after its question was withdrawn the route's
``question_unavailable``. The channels mock over their in-process stubs, so any real selection leaves the
module out of the run.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

import pytest
from tai42_skeleton.utils.tasks import cancel_and_wait

from tai42_e2e.asks import told_withdrawn, withdrawn_ask_over
from tai42_e2e.channel_doors import WHATSAPP_INBOUND_PATH, post_inbound
from tai42_e2e.manifests import BRIDGE_WHATSAPP_PHONE_ID
from tai42_e2e.probe_records import wait_decoded_records
from tai42_e2e.provider_stub import SignedInbound
from tai42_e2e.recorded_sends import wait_one_send
from tai42_e2e.route_reply_texts import QUESTION_UNAVAILABLE_TEXT, UNSUPPORTED_TEXT
from tai42_e2e.waiting import wait_for_async

from ._bridge_support import (
    TELEGRAM_INBOUND_PATH,
    BridgeHarness,
    flow_token_id,
    whatsapp_flow_action_request,
)

pytestmark = [
    pytest.mark.needs(
        "kind:identity",
        "probe-tools",
        "setting:conversations:redis",
        "setting:seeded-access-control",
        "setting:tool:notify_user",
        "store:redis",
    ),
    pytest.mark.leg("mock", "telegram", "slack", "twilio", "whatsapp"),
    pytest.mark.usefixtures("media_bridge_default_accounts"),
]

_WHATSAPP = pytest.mark.needs("kind:channels:whatsapp", "helper:channel-fake:whatsapp")
_TELEGRAM = pytest.mark.needs("kind:channels:telegram", "helper:channel-fake:telegram")


def _texts(member: str, uniq: Callable[[str], str], *languages: str) -> dict[str, dict[str, str]]:
    """``member`` worded in each of ``languages``, each text its own."""
    return {member: {language: uniq(f"{member}-{language}") for language in languages}}


@asynccontextmanager
async def _route(
    bridge: BridgeHarness,
    uniq: Callable[[str], str],
    *,
    channel: str,
    our_identity: str,
    start: dict[str, Any] | str,
    tool: str = "e2e_state_language",
    multichannel: bool = False,
    reply_texts: dict[str, dict[str, str]] | None = None,
    locale: str | None = None,
) -> AsyncIterator[None]:
    """A route of ``tool`` on ``our_identity``, for the span of one case: an identity holds one route."""
    exec_key = uniq("lang-exec")
    await bridge.mint_key(user_id=exec_key, scopes=["e2e-all"])
    route_name = uniq("lang-route").replace("_", "-")
    await bridge.create_tool_channel_route(
        route_name=route_name,
        tool=tool,
        runs_as=exec_key,
        channel=channel,
        our_identity=our_identity,
        start_expr=start if isinstance(start, str) else json.dumps(start),
        reply_texts=reply_texts,
        locale=locale,
    )
    if multichannel:
        await bridge.set_target_config(target_kind="tool", target_name=tool, multichannel=True)
    try:
        yield
    finally:
        await bridge.api().delete(f"/api/conversations/{route_name}", expect=200)
        if multichannel:
            await bridge.set_target_config(target_kind="tool", target_name=tool, multichannel=False)


async def _reads(fake: Any, *, field: str, address: str, text: str) -> None:
    """Assert ``address`` reads exactly one message carrying ``text``."""

    async def _landed() -> list[dict] | None:
        return [sent for sent in fake.sends_matching(text) if sent.get(field) == address] or None

    landed = await wait_for_async(_landed, deadline=30.0, message=f"{address} never read {text!r}")
    assert len(landed) == 1, landed


def _wa_id() -> str:
    return f"1650{uuid.uuid4().int % 10**9:09d}"


async def _post(bridge: BridgeHarness, path: str, inbound: SignedInbound) -> None:
    response = await post_inbound(bridge.stack, path, inbound, port=bridge.stack.port_b)
    assert response.status_code in (200, 204), response.text


async def _whatsapp_text(bridge: BridgeHarness, wa_id: str, text: str) -> None:
    inbound = bridge.whatsapp_inbound(phone_number_id=BRIDGE_WHATSAPP_PHONE_ID, wa_id=wa_id, text=text)
    await _post(bridge, WHATSAPP_INBOUND_PATH, inbound)


async def _whatsapp_unsupported(bridge: BridgeHarness, wa_id: str) -> None:
    """Send content the channel cannot take from ``wa_id``."""
    inbound = bridge.fake_whatsapp.build_inbound_error(
        app_secret=bridge.whatsapp_secret,
        phone_number_id=BRIDGE_WHATSAPP_PHONE_ID,
        wa_id=wa_id,
        code=131051,
        title="Unsupported message type",
    )
    await _post(bridge, WHATSAPP_INBOUND_PATH, inbound)


@_WHATSAPP
async def test_the_language_a_run_stated_words_the_next_refusal(
    media_bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    wa_id, answer = _wa_id(), uniq("lang-answer")
    texts = _texts("rejected_unsupported_type", uniq, "fr", "de")
    async with _route(
        media_bridge,
        uniq,
        channel="whatsapp",
        our_identity=BRIDGE_WHATSAPP_PHONE_ID,
        start={"locale": "de", "reply": answer},
        reply_texts=texts,
        locale="fr",
    ):
        await _whatsapp_text(media_bridge, wa_id, uniq("lang-ask"))
        await _reads(media_bridge.fake_whatsapp, field="to", address=wa_id, text=answer)

        await _whatsapp_unsupported(media_bridge, wa_id)
        german = texts["rejected_unsupported_type"]["de"]
        await _reads(media_bridge.fake_whatsapp, field="to", address=wa_id, text=german)


@_WHATSAPP
async def test_a_run_that_states_a_language_and_fails_is_answered_in_it(
    media_bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    wa_id = _wa_id()
    texts = _texts("error", uniq, "fr", "de")
    async with _route(
        media_bridge,
        uniq,
        channel="whatsapp",
        our_identity=BRIDGE_WHATSAPP_PHONE_ID,
        start={"locale": "de"},
        reply_texts=texts,
        locale="fr",
    ):
        await _whatsapp_text(media_bridge, wa_id, uniq("lang-ask"))
        await _reads(media_bridge.fake_whatsapp, field="to", address=wa_id, text=texts["error"]["de"])


@_WHATSAPP
@pytest.mark.needs("setting:hooks")
async def test_a_hook_s_run_states_the_language_of_the_recipient_it_writes_to(
    media_bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    wa_id, notice = _wa_id(), uniq("lang-notice")
    texts = _texts("rejected_unsupported_type", uniq, "fr", "de")
    hook_key, topic = uniq("lang-hook-exec"), uniq("lang-topic").replace("_", "-")
    await media_bridge.mint_key(user_id=hook_key, scopes=["e2e-all"])
    async with _route(
        media_bridge,
        uniq,
        channel="whatsapp",
        our_identity=BRIDGE_WHATSAPP_PHONE_ID,
        start={"locale": "fr", "reply": "unused"},
        reply_texts=texts,
        locale="fr",
    ):
        start = {"locale": "de", "reply": notice, "channel": "whatsapp", "recipient": wa_id}
        await media_bridge.api().post(
            "/api/hooks",
            json={
                "name": uniq("lang-hook").replace("_", "-"),
                "topic": topic,
                "target_kind": "tool",
                "target_name": "e2e_state_language",
                "start_expr": {"content": json.dumps(start)},
                "runs_as": hook_key,
            },
        )
        fired = await media_bridge.api().request_raw("POST", f"/universal_webhook/{topic}", json={})
        assert fired.status_code == 200, fired.text
        await _reads(media_bridge.fake_whatsapp, field="to", address=wa_id, text=notice)

        await _whatsapp_unsupported(media_bridge, wa_id)
        german = texts["rejected_unsupported_type"]["de"]
        await _reads(media_bridge.fake_whatsapp, field="to", address=wa_id, text=german)


@_TELEGRAM
@pytest.mark.parametrize(
    ("languages", "stored", "read"),
    [(("fr", "de"), "de", "de"), (("fr", "de"), None, "fr"), (("de",), "it", None)],
    ids=["the-persons-own", "the-routes", "built-in-english"],
)
async def test_a_refusal_reads_the_stored_language_then_the_route_s_then_english(
    media_bridge: BridgeHarness,
    uniq: Callable[[str], str],
    languages: tuple[str, ...],
    stored: str | None,
    read: str | None,
) -> None:
    chat_id = str(920000000 + uuid.uuid4().int % 10**7)
    probe = uniq("lang-person")
    texts = _texts("rejected_unsupported_type", uniq, *languages)
    async with _route(
        media_bridge,
        uniq,
        channel="telegram",
        our_identity=media_bridge.telegram_our_identity,
        tool="e2e_record",
        start=f'{{key: "{probe}", value: .person_id}}',
        multichannel=True,
        reply_texts=texts,
        locale="fr",
    ):
        first = media_bridge.telegram_inbound_text(chat_id=chat_id, text=uniq("lang-ask"))
        await _post(media_bridge, TELEGRAM_INBOUND_PATH, first)
        (person,) = await wait_decoded_records(media_bridge.stack, probe, count=1)
        if stored is not None:
            await media_bridge.api().put(
                f"/api/conversations/persons/{person['value']}/locale", json={"locale": stored}
            )

        poll = media_bridge.telegram.build_inbound_poll(secret=media_bridge.telegram_secret, chat_id=chat_id)
        await _post(media_bridge, TELEGRAM_INBOUND_PATH, poll)
        text = UNSUPPORTED_TEXT if read is None else texts["rejected_unsupported_type"][read]
        await _reads(media_bridge.telegram, field="chat_id", address=chat_id, text=text)


@_WHATSAPP
@pytest.mark.needs("kind:storage")
async def test_a_stored_text_renders_its_variant_of_the_stated_language(
    media_bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    wa_id = _wa_id()
    plain, german = uniq("lang-plain"), uniq("lang-german")
    template_id = f"{uniq('lang-text')}.txt"
    for path, content in ((template_id, plain), (f"{template_id}@de", german)):
        await media_bridge.api().post("/api/storage/resources", json={"id": path, "content_text": content})
    async with _route(
        media_bridge,
        uniq,
        channel="whatsapp",
        our_identity=BRIDGE_WHATSAPP_PHONE_ID,
        tool="e2e_localized_text",
        start={"template_id": template_id, "locale": "de-CH"},
    ):
        for text in (plain, german):
            await _whatsapp_text(media_bridge, wa_id, uniq("lang-ask"))
            await _reads(media_bridge.fake_whatsapp, field="to", address=wa_id, text=text)


@_WHATSAPP
@pytest.mark.needs("kind:interactions", "setting:tool:ask", "topology:replicas")
@pytest.mark.parametrize(
    ("languages", "stored", "read"),
    [(("fr", "de"), "de", "de"), (("fr", "de"), None, "fr"), (("de",), "it", None)],
    ids=["the-persons-own", "the-routes", "built-in-english"],
)
async def test_a_form_sent_after_its_question_was_withdrawn_reads_the_route_s_text(
    media_bridge: BridgeHarness,
    uniq: Callable[[str], str],
    languages: tuple[str, ...],
    stored: str | None,
    read: str | None,
) -> None:
    bridge, wa_id, probe, question = media_bridge, _wa_id(), uniq("lang-person"), uniq("lang-form")
    texts = _texts("question_unavailable", uniq, *languages)
    async with _route(
        bridge,
        uniq,
        channel="whatsapp",
        our_identity=BRIDGE_WHATSAPP_PHONE_ID,
        tool="e2e_record",
        start=f'{{key: "{probe}", value: .person_id}}',
        multichannel=True,
        reply_texts=texts,
        locale="fr",
    ):
        await _whatsapp_text(bridge, wa_id, uniq("lang-ask"))
        (person,) = await wait_decoded_records(bridge.stack, probe, count=1)
        if stored is not None:
            await bridge.api().put(f"/api/conversations/persons/{person['value']}/locale", json={"locale": stored})

        # An email's shape is one no control of Meta's checks, so the form's Send reaches the data endpoint.
        # A published Flow is reused for the same schema, so the description gives each case a Flow of its own.
        form = {
            "question": question,
            "channel": "whatsapp",
            "recipient": wa_id,
            "answer_format": "form",
            "schema": {
                "type": "object",
                "description": question,
                "properties": {"email": {"type": "string", "format": "email"}},
            },
        }
        ask_task = asyncio.create_task(
            withdrawn_ask_over(bridge.stack.mcp(port=bridge.stack.port_a, auth=bridge.root_token), form)
        )
        try:
            send = await wait_one_send(bridge.fake_whatsapp, question)
            parameters = send["payload"]["interactive"]["action"]["parameters"]
            (flow,) = [flow for flow in bridge.fake_whatsapp.flows if flow["id"] == parameters["flow_id"]]
            interaction_id = flow_token_id(parameters["flow_token"])
            await bridge.api().post(f"/api/interactions/{interaction_id}/cancel")
            await told_withdrawn(ask_task, interaction_id)
        finally:
            await cancel_and_wait(ask_task)

        closed, _exchange = await bridge.whatsapp_flow_request(
            whatsapp_flow_action_request(
                json.loads(flow["flow_json"]),
                screen="SCREEN_A",
                flow_token=parameters["flow_token"],
                form={"email": "alice@example.org"},
                data=parameters["flow_action_payload"]["data"],
            )
        )
        text = QUESTION_UNAVAILABLE_TEXT if read is None else texts["question_unavailable"][read]
        assert (closed.status_code, closed.json()) == (427, {"error_msg": text})
