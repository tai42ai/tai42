"""A WhatsApp number's connection, from its two ways of connecting to Meta's word that it is out of use.

Either way sets the number up at Meta: its messaging account's webhooks pointed at this deployment, its
registration with the person's PIN, and the deployment's forms key; a reconnect makes the same calls again. A
number still in use in the WhatsApp Business app is refused, and so is whatever Meta refuses, in Meta's words and
with nothing written. The sign-up way ends on Meta's code, exchanged for the token the number is connected with.

Every call carries the token of the number it is made for. A person who withholds their number is answered at
Meta's own id of them. An account event, or a refused token, takes the number out of use: its owner is told, its
messages are dropped, and a reconnect serves it again. One post carries the messages and statuses of several
numbers, and each is handled whatever ends another; each status of one message counts. A number's own limit on a
picture's size stands over the installation's.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import datetime
from typing import Any

import pytest
from fastmcp.client.client import CallToolResult

from tai42_e2e.channel_doors import WHATSAPP_INBOUND_PATH, post_inbound
from tai42_e2e.channel_recordings import recording_route_body
from tai42_e2e.channel_stubs import TINY_PNG, FakeWhatsApp, MediaBlob, VendorAnswer, VendorCall
from tai42_e2e.channel_stubs.whatsapp import TEMPLATES_PER_PAGE
from tai42_e2e.connections import (
    complete,
    connected_accounts,
    connection_view,
    connector_directory,
    reconnect,
    refused_connect,
    start_connect,
    told_out_of_use,
)
from tai42_e2e.fresh_digits import fresh_digits
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.keys import mint_admin_key
from tai42_e2e.pending_asks import is_pending
from tai42_e2e.provider_stub import SignedInbound
from tai42_e2e.recorded_sends import wait_one_send
from tai42_e2e.stack import TaiStack
from tai42_e2e.tool_calls import call_as, refusal_text, result_map
from tai42_e2e.waiting import wait_for_async

from ._support import opened_page
from ._vendor_accounts import (
    REPORTS_OF_ONE_MESSAGE,
    answer_standing,
    answering_route,
    assert_each_report_counts,
    assert_own_image_limit_counts,
    display_name,
    flow_of,
    wait_answer_unreported,
)

pytestmark = [
    pytest.mark.leg("mock", "whatsapp"),
    pytest.mark.needs(
        "kind:identity",
        "kind:connectors",
        "kind:channels:whatsapp",
        "helper:channel-fake:whatsapp",
        "topology:replicas",
        "mutable",
        "setting:seeded-access-control",
        "setting:CHANNEL_WHATSAPP_APP_SECRET",
    ),
]

_CONNECTOR = "whatsapp"
_ANSWERING = pytest.mark.needs("probe-tools", "setting:conversations:redis")

# The calls that set a number up, in the order Meta takes them.
_SET_UP = ["subscribed_apps", "register", "whatsapp_business_encryption"]

# How long the token of a sign-up lives where Meta names a life.
_TOKEN_SECONDS = 5_184_000

_EXPIRED = "Error validating access token: Session has expired."


@pytest.fixture(autouse=True)
def _reset_whatsapp(fake_whatsapp: FakeWhatsApp) -> None:
    fake_whatsapp.reset()


def _graph_error(code: int, message: str, status: int = 400) -> VendorAnswer:
    return VendorAnswer({"error": {"message": message, "type": "OAuthException", "code": code}}, status)


def _values(uniq: Callable[[str], str], **given: str) -> dict[str, str]:
    """The four values a person pastes, of a number no other case holds."""
    return {
        "phone_number_id": fresh_digits(15),
        "waba_id": fresh_digits(15),
        "access_token": uniq("token"),
        "pin": "246810",
        **given,
    }


async def _pasted(api: ApiClient, values: dict[str, str]) -> str:
    return str((await start_connect(api, _CONNECTOR, way="paste", fields=values))["connection_id"])


async def _sign_up_ended(
    api: ApiClient, state: str, code: str, phone_number_id: str, account_ids: str
) -> tuple[int, dict[str, Any]]:
    """End the flow ``state`` as the sign-up page does; the completion's status and body."""
    extras = {"phone_number_id": phone_number_id, "messaging_account_ids": account_ids}
    return await complete(api, {"state": state, "code": code}, extras)


def _marked_read(fake: FakeWhatsApp, wamid: str) -> list[VendorCall]:
    """The calls that marked the message ``wamid`` read, one that shows typing among them."""
    return [call for call in fake.calls.named("messages") if call.payload.get("message_id") == wamid]


def _calls(fake: FakeWhatsApp, token: str) -> list[str]:
    return [call.name for call in fake.calls.made if call.credential == token]


def _assert_set_up(stack: TaiStack, fake: FakeWhatsApp, *, values: dict[str, str], token: str) -> None:
    """Assert the one set-up made under ``token`` is this number's, at this deployment, with the person's PIN."""
    subscribed = {
        "token": token,
        "waba_id": values["waba_id"],
        "override_callback_uri": f"{stack.origin(stack.port_b)}{WHATSAPP_INBOUND_PATH}",
        "verify_token": stack.config.env["CHANNEL_WHATSAPP_VERIFY_TOKEN"],
    }
    assert [made for made in fake.subscriptions if made["token"] == token] == [subscribed]
    registered = {"token": token, "phone_number_id": values["phone_number_id"], "pin": values["pin"]}
    assert [made for made in fake.registrations if made["token"] == token] == [registered]
    (key,) = [made for made in fake.public_keys if made["token"] == token]
    assert key["phone_number_id"] == values["phone_number_id"]
    assert key["business_public_key"].startswith("-----BEGIN PUBLIC KEY-----"), key


async def _receive(
    stack: TaiStack,
    fake: FakeWhatsApp,
    *,
    to: str,
    text: str,
    wa_id: str | None = None,
    user_id: str | None = None,
    wamid: str | None = None,
) -> None:
    """Have Meta post one text to the number ``to``; the door takes it, whether or not it is served."""
    inbound = fake.build_inbound(
        app_secret=stack.config.env["CHANNEL_WHATSAPP_APP_SECRET"],
        phone_number_id=to,
        wa_id=wa_id,
        from_user_id=user_id,
        text=text,
        wamid=wamid,
    )
    await _taken(stack, inbound)


async def _taken(stack: TaiStack, posted: SignedInbound) -> None:
    """Post ``posted`` at the door, which takes it."""
    response = await post_inbound(stack, WHATSAPP_INBOUND_PATH, posted)
    assert response.status_code == 200, response.text


async def test_a_number_is_connected_by_signing_up_or_by_its_values(media_bridge_stack: tuple[TaiStack, str]) -> None:
    stack, _root = media_bridge_stack

    listed = (await connector_directory(stack.api(port=stack.port_a)))[_CONNECTOR]

    assert (listed["cardinality"], listed["noun"]) == ("many", {"one": "number", "many": "numbers"})
    assert listed["details_labels"] == [
        {"key": "waba_id", "label": "Messaging account id"},
        {"key": "display_phone_number", "label": "Number"},
    ]
    signup, paste = listed["ways"]
    assert (signup["id"], signup["label"], signup["kind"]) == ("signup", "Sign up with Meta", "external")
    assert (paste["id"], paste["label"], paste["kind"]) == ("paste", "Enter the values yourself", "form")
    token_label = (
        "Access token: a token of this deployment's Meta app, for a number that is not in use in the WhatsApp "
        "Business app"
    )
    pin = ("pin", "Two-step verification PIN: six digits. A number that has one gives its own.", True)
    fields = [[(field["key"], field["label"], field["secret"]) for field in way["fields"]] for way in (signup, paste)]
    assert fields == [
        [pin],
        [
            ("phone_number_id", "Phone number id", False),
            ("waba_id", "Messaging account id", False),
            ("access_token", token_label, True),
            pin,
        ],
    ]


@pytest.mark.needs("kind:interactions", "setting:tool:ask", "setting:tool:notify_user")
@pytest.mark.parametrize(("tool", "words"), [("notify_user", "message"), ("ask", "question")])
async def test_a_send_that_names_no_sender_needs_a_default_number(
    tool: str,
    words: str,
    media_bridge_stack: tuple[TaiStack, str],
    fake_whatsapp: FakeWhatsApp,
    uniq: Callable[[str], str],
) -> None:
    stack, root = media_bridge_stack
    text = uniq("from-no-number")

    refused = await call_as(
        stack, root, tool, {words: text, "channel": "whatsapp", "recipient": fresh_digits(11)}, port=stack.port_a
    )

    assert "WhatsApp channel is not configured: set CHANNEL_WHATSAPP_DEFAULT_CONNECTION." in refusal_text(refused)
    assert fake_whatsapp.sends_matching(text) == []
    assert not await is_pending(stack, stack.port_a, root, text)


@pytest.mark.needs("setting:whatsapp-tools")
async def test_the_template_tools_stand_on_the_connections_account(
    media_bridge_stack: tuple[TaiStack, str], fake_whatsapp: FakeWhatsApp, uniq: Callable[[str], str]
) -> None:
    stack, root = media_bridge_stack
    values = _values(uniq)
    account, token = values["waba_id"], values["access_token"]
    connection_id = await _pasted(stack.api(port=stack.port_a), values)

    async def called(tool: str, **arguments: Any) -> CallToolResult:
        answered = await call_as(stack, root, tool, {"connection": connection_id, **arguments}, port=stack.port_a)
        assert not answered.is_error, answered.content
        return answered

    # More than one page of them, and another account's beside.
    fake_whatsapp.templates[fresh_digits(15)] = [{"name": uniq("theirs")}]
    components = [{"type": "BODY", "text": "Your notice is ready."}]
    names = [uniq("notice") for _ in range(TEMPLATES_PER_PAGE + 1)]
    for name in names:
        template = {"name": name, "language": "en_US", "category": "UTILITY", "components": components}
        created = result_map(await called("register_whatsapp_template", **template))
        assert (created["status"], created["category"]) == ("PENDING", "UTILITY")
        assert fake_whatsapp.templates[account][-1] == {**template, "id": created["id"], "status": "PENDING"}
    listed = await called("list_whatsapp_templates")
    assert listed.structured_content == {"result": fake_whatsapp.templates[account]}
    assert result_map(await called("delete_whatsapp_template", name=names[0])) == {"success": True}
    assert [template["name"] for template in fake_whatsapp.templates[account]] == names[1:]
    asked = ("create_template", "list_templates", "delete_template")
    assert {call.credential for name in asked for call in fake_whatsapp.calls.named(name)} == {token}

    override = {"callback_uri": "https://acme.example/inbound", "verify_token": uniq("verify")}
    assert result_map(await called("subscribe_whatsapp_app")) == {"success": True}
    assert result_map(await called("subscribe_whatsapp_app", **override)) == {"success": True}
    pointed = {"override_callback_uri": override["callback_uri"], "verify_token": override["verify_token"]}
    own = {"token": token, "waba_id": account}
    assert fake_whatsapp.subscriptions[-2:] == [own, {**own, **pointed}]


async def test_a_pasted_number_is_set_up_at_meta_and_again_at_its_reconnect(
    media_bridge_stack: tuple[TaiStack, str], fake_whatsapp: FakeWhatsApp, uniq: Callable[[str], str]
) -> None:
    stack, _root = media_bridge_stack
    api = stack.api(port=stack.port_a)
    values = _values(uniq)

    made = await start_connect(api, _CONNECTOR, way="paste", fields=values)

    assert (made["account_identity"], made["state"]) == (values["phone_number_id"], "connected"), made
    assert made["details"] == {
        "waba_id": values["waba_id"],
        "display_phone_number": f"+{values['phone_number_id']}",
    }
    assert _calls(fake_whatsapp, values["access_token"]) == ["number", *_SET_UP]
    _assert_set_up(stack, fake_whatsapp, values=values, token=values["access_token"])

    renewed = {**values, "access_token": uniq("token"), "pin": "135791"}
    remade = await reconnect(stack.api(port=stack.port_b), made["connection_id"], renewed)

    assert (remade["connection_id"], remade["state"]) == (made["connection_id"], "connected"), remade
    assert _calls(fake_whatsapp, renewed["access_token"]) == ["number", *_SET_UP]
    _assert_set_up(stack, fake_whatsapp, values=renewed, token=renewed["access_token"])


async def test_a_connected_number_is_not_connected_twice(
    media_bridge_stack: tuple[TaiStack, str], fake_whatsapp: FakeWhatsApp, uniq: Callable[[str], str]
) -> None:
    stack, _root = media_bridge_stack
    api = stack.api(port=stack.port_a)
    values = _values(uniq)
    await _pasted(api, values)
    again = {**values, "access_token": uniq("token")}

    refused = await refused_connect(api, _CONNECTOR, "paste", again)

    assert refused == (409, f"{values['phone_number_id']} is already connected")
    assert _calls(fake_whatsapp, again["access_token"]) == ["number"], "a refused connect set the number up"


@pytest.mark.needs("setting:CONNECTORS_REDIRECT_URI_ALLOWLIST=stack-origins")
@pytest.mark.parametrize("shown", ["+1 555-000-1111", None], ids=["shown", "not-shown"])
async def test_a_number_in_the_business_app_is_refused(
    shown: str | None, media_bridge_stack: tuple[TaiStack, str], fake_whatsapp: FakeWhatsApp, uniq: Callable[[str], str]
) -> None:
    stack, _root = media_bridge_stack
    api = stack.api(port=stack.port_a)
    values = _values(uniq)
    number, code = values["phone_number_id"], uniq("code")
    fake_whatsapp.numbers[number] = {"is_on_biz_app": True, "display_phone_number": shown}
    reason = (
        f"{shown or number}: this number is still in use in the WhatsApp Business app. Take it out of the app first — "
        "back up its chats before: Meta deletes them with the account there — or use another number."
    )

    refused = await refused_connect(api, _CONNECTOR, "paste", values)
    started = await start_connect(api, _CONNECTOR, way="signup", fields={"pin": values["pin"]})
    ended = await _sign_up_ended(api, flow_of(started["authorize_url"])["state"], code, number, values["waba_id"])

    assert refused == (400, f"{await display_name(api, _CONNECTOR)}: {reason}")
    assert ended == (400, {"kind": "failed", "reason": reason})
    for token in (values["access_token"], f"token-of-{code}"):
        assert _calls(fake_whatsapp, token) == ["number"], "a refused number was set up"
    assert number not in await connected_accounts(api, _CONNECTOR)


@pytest.mark.parametrize(
    ("call", "answer"),
    [
        pytest.param("number", _graph_error(190, "Invalid OAuth access token.", 401), id="token"),
        pytest.param("subscribed_apps", _graph_error(200, "Permissions error", 403), id="subscription"),
        pytest.param("register", _graph_error(133005, "Two step verification PIN mismatch."), id="pin"),
        pytest.param("whatsapp_business_encryption", _graph_error(100, "Invalid business public key."), id="forms-key"),
    ],
)
async def test_what_meta_refuses_refuses_the_connect(
    call: str,
    answer: VendorAnswer,
    media_bridge_stack: tuple[TaiStack, str],
    fake_whatsapp: FakeWhatsApp,
    uniq: Callable[[str], str],
) -> None:
    stack, _root = media_bridge_stack
    api = stack.api(port=stack.port_a)
    values = _values(uniq)
    fake_whatsapp.calls.answers[call, values["access_token"]] = answer

    refused = await refused_connect(api, _CONNECTOR, "paste", values)

    assert refused == (400, f"{await display_name(api, _CONNECTOR)}: {answer.body['error']['message']}")
    assert values["phone_number_id"] not in await connected_accounts(api, _CONNECTOR)


@pytest.mark.needs(
    "setting:CONNECTORS_REDIRECT_URI_ALLOWLIST=stack-origins",
    "setting:CHANNEL_WHATSAPP_APP_ID",
    "setting:CHANNEL_WHATSAPP_SIGNUP_CONFIG_ID",
)
async def test_a_number_signs_up_on_the_page_and_reconnects_with_its_own_pin(
    media_bridge_stack: tuple[TaiStack, str], fake_whatsapp: FakeWhatsApp, uniq: Callable[[str], str]
) -> None:
    stack, _root = media_bridge_stack
    env = stack.config.env
    api_a, api_b = stack.api(port=stack.port_a), stack.api(port=stack.port_b)
    values = _values(uniq)
    started = await start_connect(api_a, _CONNECTOR, way="signup", fields={"pin": values["pin"]})
    page_url = started["authorize_url"]
    assert page_url.startswith(f"{stack.origin(stack.port_a)}/api/channels/whatsapp/signup?"), page_url
    flow = flow_of(page_url)
    assert flow["operation"] == "connect"

    page = await opened_page(page_url)
    assert (page.status_code, page.headers["cache-control"]) == (200, "no-store"), page.text
    assert "Connect a WhatsApp number" in page.text
    assert f'data-app="{env["CHANNEL_WHATSAPP_APP_ID"]}"' in page.text
    assert f'data-config="{env["CHANNEL_WHATSAPP_SIGNUP_CONFIG_ID"]}"' in page.text
    for hidden in (flow["state"], env["CHANNEL_WHATSAPP_APP_SECRET"], env["CHANNEL_WHATSAPP_VERIFY_TOKEN"]):
        assert hidden not in page.text

    code = uniq("code")
    fake_whatsapp.token_lifetimes[code] = _TOKEN_SECONDS
    status, ended = await _sign_up_ended(api_b, flow["state"], code, values["phone_number_id"], values["waba_id"])

    assert (status, ended["kind"]) == (200, "success"), ended
    (exchanged,) = [made for made in fake_whatsapp.exchanges if made["code"] == code]
    assert exchanged["client_id"] == env["CHANNEL_WHATSAPP_APP_ID"]
    assert exchanged["client_secret"] == env["CHANNEL_WHATSAPP_APP_SECRET"]
    made = await connection_view(api_a, ended["connection_id"])
    assert (made["way"], made["account_identity"]) == ("signup", values["phone_number_id"]), made
    shown = f"+{values['phone_number_id']}"
    assert made["details"] == {"waba_id": values["waba_id"], "display_phone_number": shown}
    expires, written = (datetime.fromisoformat(made[at]) for at in ("access_token_expires_at", "credential_written_at"))
    # Meta counts from the exchange, which comes just before the write.
    assert _TOKEN_SECONDS - 60 < (expires - written).total_seconds() <= _TOKEN_SECONDS, made
    _assert_set_up(stack, fake_whatsapp, values=values, token=exchanged["access_token"])

    flow = flow_of((await reconnect(api_b, made["connection_id"]))["authorize_url"])
    assert flow["operation"] == "reconnect"
    # The person picks another account's number on the page: the connection stays its own number's.
    code, picked = uniq("code"), fresh_digits(15)
    status, ended = await _sign_up_ended(api_a, flow["state"], code, picked, fresh_digits(15))
    assert (status, ended.get("connection_id")) == (200, made["connection_id"]), ended
    remade = await connection_view(api_a, made["connection_id"])
    assert (remade["account_identity"], remade["access_token_expires_at"]) == (values["phone_number_id"], None), remade
    assert remade["details"] == made["details"]
    (read,) = fake_whatsapp.calls.named("number", f"token-of-{code}")
    assert read.payload["phone_number_id"] == values["phone_number_id"]
    assert picked not in await connected_accounts(api_a, _CONNECTOR)
    _assert_set_up(stack, fake_whatsapp, values=values, token=f"token-of-{code}")


@pytest.mark.needs("setting:CONNECTORS_REDIRECT_URI_ALLOWLIST=stack-origins")
async def test_a_sign_up_that_names_no_one_messaging_account_is_refused(
    media_bridge_stack: tuple[TaiStack, str], fake_whatsapp: FakeWhatsApp, uniq: Callable[[str], str]
) -> None:
    stack, _root = media_bridge_stack
    api = stack.api(port=stack.port_a)
    number, code = fresh_digits(15), uniq("code")
    started = await start_connect(api, _CONNECTOR, way="signup", fields={"pin": "246810"})
    two_accounts = f"{fresh_digits(15)},{fresh_digits(15)}"

    ended = await _sign_up_ended(api, flow_of(started["authorize_url"])["state"], code, number, two_accounts)

    reason = (
        "The sign-up did not hand back one number and its one messaging account. "
        "Connect the number by entering its values yourself."
    )
    assert ended == (400, {"kind": "failed", "reason": reason})
    assert fake_whatsapp.calls.named("exchange", code) == [], "a code of no one account was exchanged"
    assert number not in await connected_accounts(api, _CONNECTOR)


@pytest.mark.needs("setting:CONNECTORS_REDIRECT_URI_ALLOWLIST=stack-origins")
async def test_a_code_meta_refuses_ends_the_sign_up_in_its_words(
    media_bridge_stack: tuple[TaiStack, str], fake_whatsapp: FakeWhatsApp, uniq: Callable[[str], str]
) -> None:
    stack, _root = media_bridge_stack
    api = stack.api(port=stack.port_a)
    number, code = fresh_digits(15), uniq("code")
    fake_whatsapp.calls.answers["exchange", code] = _graph_error(100, "This authorization code has been used.")
    started = await start_connect(api, _CONNECTOR, way="signup", fields={"pin": "246810"})

    ended = await _sign_up_ended(api, flow_of(started["authorize_url"])["state"], code, number, fresh_digits(15))

    assert ended == (400, {"kind": "failed", "reason": "This authorization code has been used."})
    assert number not in await connected_accounts(api, _CONNECTOR)


@_ANSWERING
async def test_each_number_answers_with_its_own_token(
    media_bridge_stack: tuple[TaiStack, str], fake_whatsapp: FakeWhatsApp, uniq: Callable[[str], str]
) -> None:
    stack, _root = media_bridge_stack
    api = stack.api(port=stack.port_a)
    person = fresh_digits(11)
    for values in (_values(uniq), _values(uniq)):
        await answering_route(api, uniq, "whatsapp", await _pasted(api, values))
        number, token = values["phone_number_id"], values["access_token"]
        text, caption, media_id, wamid = uniq("to-its-number"), uniq("caption"), uniq("media"), uniq("wamid")

        # Meta posts the message twice; the second is one already handled.
        for _ in range(2):
            await _receive(stack, fake_whatsapp, to=number, wa_id=person, text=text, wamid=wamid)

        sent = await wait_one_send(fake_whatsapp, text)
        assert (sent["phone_number_id"], sent["token"], sent["to"]) == (number, token, person)
        (read,) = [call for call in _marked_read(fake_whatsapp, wamid) if "typing_indicator" not in call.payload]
        assert (read.credential, read.payload["phone_number_id"]) == (token, number)

        fake_whatsapp.media_meta[media_id] = {"mime_type": "image/png", "file_size": len(TINY_PNG)}
        fake_whatsapp.media[media_id] = MediaBlob(body=TINY_PNG, content_type="image/png")
        image = fake_whatsapp.build_inbound_image(
            app_secret=stack.config.env["CHANNEL_WHATSAPP_APP_SECRET"],
            phone_number_id=number,
            wa_id=person,
            media_id=media_id,
            caption=caption,
        )
        response = await post_inbound(stack, WHATSAPP_INBOUND_PATH, image)
        assert response.status_code == 200, response.text
        await wait_one_send(fake_whatsapp, caption)
        for name in ("media", "media_download"):
            (fetched,) = [call for call in fake_whatsapp.calls.named(name) if call.payload["media_id"] == media_id]
            assert fetched.credential == token


@_ANSWERING
async def test_a_post_of_several_numbers_has_each_item_handled(
    media_bridge_stack: tuple[TaiStack, str], fake_whatsapp: FakeWhatsApp, uniq: Callable[[str], str]
) -> None:
    stack, _root = media_bridge_stack
    api = stack.api(port=stack.port_a)
    secret = stack.config.env["CHANNEL_WHATSAPP_APP_SECRET"]
    out_of_use, served = _values(uniq), _values(uniq)
    ended = await _pasted(api, out_of_use)
    await answering_route(api, uniq, "whatsapp", ended)
    route = await answering_route(api, uniq, "whatsapp", await _pasted(api, served))
    event = _ban_state("DISABLE")("", out_of_use["waba_id"])
    await _taken(
        stack, fake_whatsapp.build_account_update(app_secret=secret, waba_id=out_of_use["waba_id"], value=event)
    )
    assert (await connection_view(api, ended))["state"] == "error"
    answered, earlier = fresh_digits(11), uniq("earlier")
    await _receive(stack, fake_whatsapp, to=served["phone_number_id"], wa_id=answered, text=earlier)
    sent = await wait_one_send(fake_whatsapp, earlier)
    await wait_answer_unreported(api, route, answered)

    def message(number: str, person: str, text: str) -> SignedInbound:
        return fake_whatsapp.build_inbound(
            app_secret=secret, phone_number_id=number, wa_id=person, text=text, wamid=f"wamid.{text}"
        )

    number = served["phone_number_id"]
    status = fake_whatsapp.build_status(
        app_secret=secret, phone_number_id=number, wamid=sent["wamid"], status="delivered", recipient_id=answered
    )
    dropped = {uniq("out-of-use"): out_of_use["phone_number_id"], uniq("not-connected"): fresh_digits(15)}
    ends_first, ends_beside = (message(to, fresh_digits(11), text) for text, to in dropped.items())
    asked = {uniq("first"): fresh_digits(11), uniq("second"): fresh_digits(11)}
    messages = [message(number, person, text) for text, person in asked.items()]
    batch = fake_whatsapp.build_batch([[ends_first], [ends_beside, status, *messages]], app_secret=secret)
    await _taken(stack, batch)

    assert await answer_standing(api, route, answered) == ("delivered", {sent["wamid"]: "delivered"})
    for text, person in asked.items():
        reply = await wait_one_send(fake_whatsapp, text)
        assert (reply["phone_number_id"], reply["token"], reply["to"]) == (number, served["access_token"], person)
    for text in dropped:
        # A message that is served is marked read before the door answers.
        assert _marked_read(fake_whatsapp, f"wamid.{text}") == [], "a message to a number not in use was served"
        assert fake_whatsapp.sends_matching(text) == []


@_ANSWERING
@REPORTS_OF_ONE_MESSAGE
async def test_each_status_of_one_message_counts(
    reports: list[tuple[str, str]],
    media_bridge_stack: tuple[TaiStack, str],
    fake_whatsapp: FakeWhatsApp,
    uniq: Callable[[str], str],
) -> None:
    stack, _root = media_bridge_stack
    api = stack.api(port=stack.port_a)
    values = _values(uniq)
    route = await answering_route(api, uniq, "whatsapp", await _pasted(api, values))
    number, person, text = values["phone_number_id"], fresh_digits(11), uniq("reported")
    await _receive(stack, fake_whatsapp, to=number, wa_id=person, text=text)
    wamid = (await wait_one_send(fake_whatsapp, text))["wamid"]

    async def post(status: str) -> None:
        secret = stack.config.env["CHANNEL_WHATSAPP_APP_SECRET"]
        await _taken(
            stack,
            fake_whatsapp.build_status(
                app_secret=secret, phone_number_id=number, wamid=wamid, status=status, recipient_id=person
            ),
        )

    await assert_each_report_counts(api, route, person, wamid, reports, post)


@_ANSWERING
async def test_typing_shows_on_the_persons_message_while_its_answer_is_made(
    media_bridge_stack: tuple[TaiStack, str], fake_whatsapp: FakeWhatsApp, uniq: Callable[[str], str]
) -> None:
    stack, _root = media_bridge_stack
    api = stack.api(port=stack.port_a)
    values = _values(uniq)
    runs_as, _token = await mint_admin_key(api, uniq)
    route = recording_route_body(
        channel="whatsapp",
        target_kind="tool",
        target_name="e2e_overlap_probe",
        runs_as=runs_as,
        connection_id=await _pasted(api, values),
    )
    held = {"content": f'{{key: "{uniq("held")}", message: .message, hold_seconds: 3}}'}
    await api.post(f"/api/conversations/{uniq('held-route').replace('_', '-')}", json={**route, "start_expr": held})
    number, text, wamid = values["phone_number_id"], uniq("slow"), uniq("wamid")

    await _receive(stack, fake_whatsapp, to=number, wa_id=fresh_digits(11), text=text, wamid=wamid)
    await wait_one_send(fake_whatsapp, text)

    (typing,) = [call for call in _marked_read(fake_whatsapp, wamid) if "typing_indicator" in call.payload]
    assert (typing.credential, typing.payload["phone_number_id"]) == (values["access_token"], number)
    assert typing.payload["typing_indicator"] == {"type": "text"}


@_ANSWERING
@pytest.mark.parametrize("withheld", [True, False], ids=["number-withheld", "number-given"])
async def test_a_person_who_withholds_their_number_is_answered_at_metas_id(
    withheld: bool,
    media_bridge_stack: tuple[TaiStack, str],
    fake_whatsapp: FakeWhatsApp,
    uniq: Callable[[str], str],
) -> None:
    stack, _root = media_bridge_stack
    api = stack.api(port=stack.port_a)
    values = _values(uniq)
    await answering_route(api, uniq, "whatsapp", await _pasted(api, values))
    number = None if withheld else fresh_digits(11)
    user_id = f"US.{fresh_digits(16)}"
    text = uniq("who-asks")

    await _receive(stack, fake_whatsapp, to=values["phone_number_id"], wa_id=number, user_id=user_id, text=text)

    sent = await wait_one_send(fake_whatsapp, text)
    assert (sent["to"], sent["recipient"]) == ((None, user_id) if withheld else (number, None)), sent


def _uninstalled(app_id: str, waba_id: str) -> dict[str, Any]:
    return {"event": "PARTNER_APP_UNINSTALLED", "waba_info": {"waba_id": waba_id, "partner_app_id": app_id}}


def _ban_state(state: str) -> Callable[[str, str], dict[str, Any]]:
    return lambda _app_id, _waba_id: {"event": "DISABLED_UPDATE", "ban_info": {"waba_ban_state": state}}


@_ANSWERING
@pytest.mark.needs("setting:CHANNEL_WHATSAPP_APP_ID")
@pytest.mark.parametrize(
    ("event", "said"),
    [
        pytest.param(
            _uninstalled,
            "WhatsApp reported PARTNER_APP_UNINSTALLED: the business removed the app from this account.",
            id="uninstalled",
        ),
        pytest.param(
            _ban_state("DISABLE"),
            "WhatsApp reported DISABLED_UPDATE: this WhatsApp Business account is disabled.",
            id="disabled",
        ),
    ],
)
async def test_an_account_event_takes_every_number_of_the_account_out_of_use(
    event: Callable[[str, str], dict[str, Any]],
    said: str,
    media_bridge_stack: tuple[TaiStack, str],
    fake_whatsapp: FakeWhatsApp,
    uniq: Callable[[str], str],
) -> None:
    stack, _root = media_bridge_stack
    env = stack.config.env
    api = stack.api(port=stack.port_a)
    values = _values(uniq)
    number = await _pasted(api, values)
    sibling = await _pasted(api, _values(uniq, waba_id=values["waba_id"]))
    stranger = await _pasted(api, _values(uniq))
    await answering_route(api, uniq, "whatsapp", number)

    def posted(valid: bool) -> SignedInbound:
        return fake_whatsapp.build_account_update(
            app_secret=env["CHANNEL_WHATSAPP_APP_SECRET"],
            waba_id=values["waba_id"],
            value=event(env["CHANNEL_WHATSAPP_APP_ID"], values["waba_id"]),
            valid=valid,
        )

    forged = await post_inbound(stack, WHATSAPP_INBOUND_PATH, posted(valid=False))
    assert forged.status_code == 401, forged.text
    assert (await connection_view(api, number))["state"] == "connected", "a forged event took the number out of use"

    genuine = await post_inbound(stack, WHATSAPP_INBOUND_PATH, posted(valid=True))
    assert genuine.status_code == 200, genuine.text
    await told_out_of_use(api, number, said)
    await told_out_of_use(api, sibling, said)
    assert (await connection_view(api, stranger))["state"] == "connected"

    person, dropped, served = fresh_digits(11), uniq("while-out"), uniq("once-back")
    await _receive(stack, fake_whatsapp, to=values["phone_number_id"], wa_id=person, text=dropped)
    await reconnect(api, number, values)
    await _receive(stack, fake_whatsapp, to=values["phone_number_id"], wa_id=person, text=served)
    await wait_one_send(fake_whatsapp, served)
    assert fake_whatsapp.sends_matching(dropped) == [], "a number out of use answered"


@pytest.mark.needs("setting:CHANNEL_WHATSAPP_APP_ID")
@pytest.mark.parametrize(
    "event",
    [
        pytest.param(lambda _app_id, waba_id: _uninstalled(fresh_digits(15), waba_id), id="another-app-uninstalled"),
        pytest.param(_ban_state("SCHEDULE_FOR_DISABLE"), id="disable-scheduled"),
        pytest.param(_ban_state("REINSTATE"), id="reinstated"),
    ],
)
async def test_an_event_that_ends_no_use_changes_nothing(
    event: Callable[[str, str], dict[str, Any]],
    media_bridge_stack: tuple[TaiStack, str],
    fake_whatsapp: FakeWhatsApp,
    uniq: Callable[[str], str],
) -> None:
    stack, _root = media_bridge_stack
    api = stack.api(port=stack.port_a)
    values = _values(uniq)
    number = await _pasted(api, values)
    env = stack.config.env
    posted = fake_whatsapp.build_account_update(
        app_secret=env["CHANNEL_WHATSAPP_APP_SECRET"],
        waba_id=values["waba_id"],
        value=event(env["CHANNEL_WHATSAPP_APP_ID"], values["waba_id"]),
    )

    response = await post_inbound(stack, WHATSAPP_INBOUND_PATH, posted)

    assert response.status_code == 200, response.text
    assert (await connection_view(api, number))["state"] == "connected"


@_ANSWERING
@pytest.mark.parametrize(
    ("code", "said"),
    [
        pytest.param(190, _EXPIRED, id="expired"),
        pytest.param(0, "We were unable to authenticate the app user.", id="not-authenticated"),
    ],
)
async def test_a_refused_token_takes_the_number_out_of_use_until_its_reconnect(
    code: int,
    said: str,
    media_bridge_stack: tuple[TaiStack, str],
    fake_whatsapp: FakeWhatsApp,
    uniq: Callable[[str], str],
) -> None:
    stack, _root = media_bridge_stack
    api = stack.api(port=stack.port_a)
    values = _values(uniq)
    number = await _pasted(api, values)
    await answering_route(api, uniq, "whatsapp", number)
    person = fresh_digits(11)
    fake_whatsapp.calls.answers["messages", values["access_token"]] = _graph_error(code, said, 401)

    await _receive(stack, fake_whatsapp, to=values["phone_number_id"], wa_id=person, text=uniq("refused"))
    await told_out_of_use(api, number, said)

    renewed = {**values, "access_token": uniq("token")}
    await reconnect(api, number, renewed)
    text = uniq("once-back")
    await _receive(stack, fake_whatsapp, to=values["phone_number_id"], wa_id=person, text=text)
    sent = await wait_one_send(fake_whatsapp, text)
    assert sent["token"] == renewed["access_token"]


@_ANSWERING
async def test_a_refusal_that_is_not_of_the_token_leaves_the_number_in_use(
    media_bridge_stack: tuple[TaiStack, str], fake_whatsapp: FakeWhatsApp, uniq: Callable[[str], str]
) -> None:
    stack, _root = media_bridge_stack
    api = stack.api(port=stack.port_a)
    values = _values(uniq)
    number, token = await _pasted(api, values), values["access_token"]
    await answering_route(api, uniq, "whatsapp", number)
    person, refused, served = fresh_digits(11), uniq("refused"), uniq("served")
    fake_whatsapp.calls.answers["messages", token] = _graph_error(131030, "Recipient phone number not in allowed list")

    async def answered() -> bool:
        return any(refused in json.dumps(call.payload) for call in fake_whatsapp.calls.named("messages", token))

    await _receive(stack, fake_whatsapp, to=values["phone_number_id"], wa_id=person, text=refused)
    await wait_for_async(answered, deadline=20.0, message="the message was never answered")
    del fake_whatsapp.calls.answers["messages", token]

    await _receive(stack, fake_whatsapp, to=values["phone_number_id"], wa_id=person, text=served)
    assert (await wait_one_send(fake_whatsapp, served))["token"] == token
    assert (await connection_view(api, number))["state"] == "connected"


async def test_a_disconnect_asks_nothing_of_meta_and_frees_the_number(
    media_bridge_stack: tuple[TaiStack, str], fake_whatsapp: FakeWhatsApp, uniq: Callable[[str], str]
) -> None:
    stack, _root = media_bridge_stack
    api = stack.api(port=stack.port_a)
    values = _values(uniq)
    number = await _pasted(api, values)
    before = _calls(fake_whatsapp, values["access_token"])

    ended = await api.delete(f"/api/connections/{number}")

    assert ended["vendor_revocation"] == "skipped", ended
    assert _calls(fake_whatsapp, values["access_token"]) == before
    assert await _pasted(api, {**values, "access_token": uniq("token")}) != number


@_ANSWERING
@pytest.mark.needs("kind:storage", "setting:MEDIA_INGEST_MAX_IMAGE_BYTES=8192")
async def test_a_numbers_own_limit_refuses_a_picture_the_installations_takes(
    media_bridge_stack: tuple[TaiStack, str], fake_whatsapp: FakeWhatsApp, uniq: Callable[[str], str]
) -> None:
    stack, _root = media_bridge_stack
    api = stack.api(port=stack.port_a)
    values, person = _values(uniq), fresh_digits(11)
    connection_id = await _pasted(api, values)
    await answering_route(api, uniq, "whatsapp", connection_id)

    async def post_picture() -> None:
        media_id = uniq("media")
        fake_whatsapp.media_meta[media_id] = {"mime_type": "image/png", "file_size": len(TINY_PNG)}
        fake_whatsapp.media[media_id] = MediaBlob(body=TINY_PNG, content_type="image/png")
        picture = fake_whatsapp.build_inbound_image(
            app_secret=stack.config.env["CHANNEL_WHATSAPP_APP_SECRET"],
            phone_number_id=values["phone_number_id"],
            wa_id=person,
            media_id=media_id,
            mime_type="image/png",
        )
        await _taken(stack, picture)

    def said() -> list[str]:
        return [sent["body"] for sent in fake_whatsapp.sent if sent["to"] == person]

    await assert_own_image_limit_counts(api, connection_id, post_picture, said)
