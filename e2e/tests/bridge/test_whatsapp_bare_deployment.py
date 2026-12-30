"""WhatsApp on a deployment that set no forms key and left the rest to the probe and the recipient list.

A number connects there with the two acts that need no key, and a form Meta's controls cannot check alone, which needs
the data endpoint, is refused at its send with the setting's name; a session's such form goes out as the link to its
page. A token Meta refuses is found by the probe with no send made, and its owner told. An entry of the recipient list
typed with marks admits the number.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e.api_routes import route_opened_session
from tai42_e2e.channel_recordings import recording_route
from tai42_e2e.channel_stubs import FakeWhatsApp, VendorAnswer
from tai42_e2e.connections import told_out_of_use
from tai42_e2e.fresh_digits import fresh_digits
from tai42_e2e.keys import mint_admin_key
from tai42_e2e.manifests import BRIDGE_WHATSAPP_LISTED_CLIENT
from tai42_e2e.pending_asks import is_pending
from tai42_e2e.recorded_sends import wait_one_send
from tai42_e2e.session_setup import close, template
from tai42_e2e.stack import TaiStack
from tai42_e2e.tool_calls import answer_of, call_as, refusal_text

from ._bridge_support import new_whatsapp_number, post_whatsapp

pytestmark = [
    pytest.mark.needs(
        "kind:channels:whatsapp",
        "kind:connectors",
        "kind:identity",
        "helper:whatsapp",
        "setting:conversations",
        "setting:seeded-access-control",
        "setting:tool:ask",
        "setting:tool:notify_user",
        "topology:replicas",
    ),
    pytest.mark.leg("mock", "whatsapp"),
    pytest.mark.usefixtures("whatsapp_bare_default_accounts"),
]

#: A form with a value no control of Meta's checks alone.
_CHECKED_FORM = {
    "type": "object",
    "properties": {"address": {"type": "string", "format": "email", "title": "Address"}},
    "required": ["address"],
}


async def test_a_number_connects_and_a_form_that_needs_the_forms_key_is_refused_at_its_send(
    whatsapp_bare_stack: tuple[TaiStack, str], fake_whatsapp: FakeWhatsApp, uniq: Callable[[str], str]
) -> None:
    stack, root = whatsapp_bare_stack
    _number, fields = await new_whatsapp_number(stack.api(port=stack.port_a), uniq)
    # The probe reads a number whenever it is due.
    acts = [call.name for call in fake_whatsapp.calls.made if call.credential == fields["access_token"]]
    assert [name for name in acts if name != "number"] == ["subscribed_apps", "register"]

    sends: list[tuple[str, dict[str, Any]]] = [
        ("notify_user", {"message": uniq("notice")}),
        ("ask", {"question": uniq("question"), "answer_format": "form"}),
    ]
    for tool, words in sends:
        form = {**words, "channel": "whatsapp", "recipient": fresh_digits(13), "schema": _CHECKED_FORM}
        refused = await call_as(stack, root, tool, form, port=stack.port_a)
        text = next(iter(words.values()))
        missing = "WhatsApp channel is not configured: set CHANNEL_WHATSAPP_FLOW_PRIVATE_KEY."
        assert missing in refusal_text(refused), tool
        assert fake_whatsapp.sends_matching(text) == [], tool
        assert not await is_pending(stack, stack.port_a, root, text), tool
    assert fake_whatsapp.flows == []


@pytest.mark.needs("setting:agent-kind:e2e-fake-kind", "store:redis")
async def test_a_sessions_form_that_needs_the_forms_key_goes_out_as_its_link(
    whatsapp_bare_stack: tuple[TaiStack, str], fake_whatsapp: FakeWhatsApp, uniq: Callable[[str], str]
) -> None:
    stack, _root = whatsapp_bare_stack
    api = stack.api(port=stack.port_b)
    number, fields = await new_whatsapp_number(api, uniq)
    runs_as, _token = await mint_admin_key(api, uniq)
    question = uniq("form-question")
    asks = {"question": question, "answer_format": "form", "schema": _CHECKED_FORM}
    agent = await template(api, uniq, tools=["ask"], kind_settings={"call_tool": "ask", "call_arguments": asks})
    async with recording_route(
        api,
        uniq("bare-route").replace("_", "-"),
        channel="whatsapp",
        connection_id=number,
        target_kind="agent",
        target_name=agent,
        runs_as=runs_as,
    ) as route:
        inbound = fake_whatsapp.build_inbound(
            app_secret=stack.config.env["CHANNEL_WHATSAPP_APP_SECRET"],
            phone_number_id=fields["phone_number_id"],
            wa_id=fresh_digits(13),
            text="go",
        )
        await post_whatsapp(stack, inbound)
        session_id = await route_opened_session(api, route)
        try:
            sent = await wait_one_send(fake_whatsapp, question)
        finally:
            await close(api, session_id)
    page = f"{stack.origin(stack.port_b)}/sessions/{session_id}"
    assert (sent["type"], sent["body"]) == ("text", f"{question}\n\nAnswer here: {page}")


async def test_a_token_meta_refuses_is_found_by_the_probe_with_no_send(
    whatsapp_bare_stack: tuple[TaiStack, str], fake_whatsapp: FakeWhatsApp, uniq: Callable[[str], str]
) -> None:
    stack, _root = whatsapp_bare_stack
    api = stack.api(port=stack.port_a)
    number, fields = await new_whatsapp_number(api, uniq)
    token, said = fields["access_token"], "Error validating access token: Session has expired."
    refusal = {"error": {"message": said, "type": "OAuthException", "code": 190}}
    fake_whatsapp.calls.answers["number", token] = VendorAnswer(refusal, 401)

    await told_out_of_use(api, number, said)

    assert fake_whatsapp.calls.named("messages", token) == []


async def test_a_list_entry_typed_with_marks_admits_the_number_to_a_template(
    whatsapp_bare_stack: tuple[TaiStack, str], fake_whatsapp: FakeWhatsApp, uniq: Callable[[str], str]
) -> None:
    stack, root = whatsapp_bare_stack

    async def sent_to(person: str) -> tuple[Any, list[dict[str, Any]]]:
        name = uniq("listed-template")
        notice = {"message": f"{name} body", "channel": "whatsapp", "recipient": person}
        content = {"template": {"name": name, "language": "en_US"}}
        result = await call_as(stack, root, "notify_user", {**notice, **content}, port=stack.port_a)
        return result, fake_whatsapp.payloads_matching(name)

    # Neither has written: the list alone tells them apart.
    told, sends = await sent_to(BRIDGE_WHATSAPP_LISTED_CLIENT)
    assert "notification sent via 'whatsapp'" in str(answer_of(told))
    assert [(send["type"], send["to"]) for send in sends] == [("template", BRIDGE_WHATSAPP_LISTED_CLIENT)]
    refused, sends = await sent_to(fresh_digits(11))
    assert "not on CHANNEL_WHATSAPP_ALLOWED_RECIPIENTS" in refusal_text(refused)
    assert sends == []
