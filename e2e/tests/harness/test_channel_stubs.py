"""Harness self-tests for the channel-provider stubs and the ``channel_modules``
manifest key: each stub records the plugin's outbound call and mints the id the real
provider would, answers a loud 500 on any unscripted path, and resets; the channel
profile carries its four medium plugins, the auth profile carries the deliver-only
stub_channel, and a bare profile omits the key entirely."""

from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest

from tai42_e2e import StackResources
from tai42_e2e.channel_stubs import (
    SLACK_BOT_USER,
    SLACK_TEAM,
    TINY_PNG,
    FakeSlack,
    FakeTelegram,
    FakeTwilio,
    FakeWhatsApp,
    MediaBlob,
    ReceiptDoor,
    SentFile,
    VendorAnswer,
)
from tai42_e2e.manifests import build_auth_stack, build_bare_stack, build_channel_stack
from tai42_e2e.provider_stub import SignedInbound
from tai42_e2e.settings import HarnessSettings
from tai42_e2e.variants import resolve_variants
from tai42_e2e_waiting import wait_for_async

from ._resources_support import UNSERVED_BROKER_URL, UNSERVED_URL, never_booted_resources

pytestmark = pytest.mark.needs("no-stack")


async def test_fake_telegram_records_mints_and_fails_loud() -> None:
    stub = FakeTelegram()
    stub.start()
    try:
        async with httpx.AsyncClient(base_url=stub.api_base_url, timeout=5.0) as client:
            first = await client.post("/botTKN/sendMessage", json={"chat_id": "111", "text": "hi", "reply_markup": {}})
            second = await client.post("/botTKN/sendMessage", json={"chat_id": "111", "text": "yo"})
            assert first.status_code == 200
            id1 = first.json()["result"]["message_id"]
            id2 = second.json()["result"]["message_id"]
            assert id2 > id1  # monotonic minted ids
            # A real Message object carries a NUMERIC ``chat.id`` (never the raw string the
            # send addressed) — the writer requires an int to scope its correlation anchor.
            assert first.json()["result"]["chat"]["id"] == 111
            assert [r["text"] for r in stub.sent] == ["hi", "yo"]
            assert stub.sent[0]["message_id"] == id1

            # sendPhoto returns the same Message shape (numeric ``chat.id`` + minted id) and
            # records the caption as the searchable text — a media notification's send path.
            photo = await client.post(
                "/botTKN/sendPhoto",
                data={"chat_id": "111", "caption": "cap", "reply_markup": '{"inline_keyboard": []}'},
                files={"photo": ("p.png", TINY_PNG, "image/png")},
            )
            assert photo.status_code == 200
            assert photo.json()["result"]["chat"]["id"] == 111
            assert photo.json()["result"]["message_id"] > id2
            assert stub.sent[-1]["text"] == "cap"
            assert stub.sent[-1]["method"] == "sendPhoto"
            assert stub.sent[-1]["file"] == SentFile("p.png", TINY_PNG, "image/png")
            assert stub.sent[-1]["reply_markup"] == {"inline_keyboard": []}

            hook = await client.post("/botTKN/setWebhook", json={"url": "http://x/inbound", "secret_token": "s"})
            assert hook.json() == {"ok": True, "result": True}
            assert stub.webhooks[0]["secret_token"] == "s"

            # Any unforeseen Bot API call is a loud 500 (the LlmStub unscripted rule).
            assert (await client.post("/botTKN/getUpdates", json={})).status_code == 500

        stub.reset()
        assert stub.sent == []
        assert stub.webhooks == []
    finally:
        stub.stop()


@pytest.mark.parametrize(
    ("method", "field"), [("sendDocument", "document"), ("sendVideo", "video"), ("sendAudio", "audio")]
)
async def test_fake_telegram_takes_a_file_as_an_upload_alone(method: str, field: str) -> None:
    stub = FakeTelegram()
    stub.start()
    try:
        async with httpx.AsyncClient(base_url=stub.api_base_url, timeout=5.0) as client:
            url = f"/botTKN/{method}"
            sent = await client.post(url, data={"chat_id": "111"}, files={field: ("a.bin", b"abc", "text/plain")})
            assert sent.json()["result"]["chat"]["id"] == 111
            by_address = await client.post(url, data={"chat_id": "111", field: "https://x/a.bin"})
            assert (by_address.status_code, by_address.json()["ok"]) == (400, False)
        (record,) = stub.sent
        assert (record["method"], record["file"]) == (method, SentFile("a.bin", b"abc", "text/plain"))
    finally:
        stub.stop()


async def test_fake_telegram_takes_a_location_and_a_venue() -> None:
    stub = FakeTelegram()
    stub.start()
    try:
        async with httpx.AsyncClient(base_url=stub.api_base_url, timeout=5.0) as client:
            pin = {"chat_id": "111", "latitude": 1.5, "longitude": 2.5}
            await client.post("/botTKN/sendLocation", json=pin)
            await client.post("/botTKN/sendVenue", json={**pin, "title": "Acme", "address": "1 Main St"})
        location, venue = stub.sent
        assert (location["method"], location["latitude"], location["longitude"]) == ("sendLocation", 1.5, 2.5)
        assert (venue["method"], venue["text"], venue["address"]) == ("sendVenue", "Acme", "1 Main St")
    finally:
        stub.stop()


async def test_fake_telegram_refuses_a_web_app_button_outside_a_private_chat() -> None:
    stub = FakeTelegram()
    stub.start()
    web_app = {"inline_keyboard": [[{"text": "Open", "web_app": {"url": "https://x/form"}}]]}
    link = {"inline_keyboard": [[{"text": "Open", "url": "https://x/form"}]]}
    try:
        async with httpx.AsyncClient(base_url=stub.api_base_url, timeout=5.0) as client:

            async def status(chat_id: str, reply_markup: dict[str, Any]) -> int:
                message = {"chat_id": chat_id, "text": "hi", "reply_markup": reply_markup}
                return (await client.post("/botTKN/sendMessage", json=message)).status_code

            for chat_id in ("-1001234567890", "-4321", "@acme_room"):
                assert await status(chat_id, web_app) == 400, chat_id
                assert await status(chat_id, link) == 200, chat_id
            assert await status("111", web_app) == 200
        assert [record["reply_markup"] for record in stub.sent] == [link, link, link, web_app]
    finally:
        stub.stop()


def test_fake_telegram_names_who_replied_and_who_tapped() -> None:
    stub = FakeTelegram()
    reply = {"secret": "s", "reply_to_message_id": 7, "text": "yes"}
    tap = {"secret": "s", "message_id": 7, "data": "token"}

    alone = json.loads(stub.build_inbound(chat_id="111", **reply).body)["message"]
    assert (alone["chat"]["id"], alone["from"]["id"], alone["reply_to_message"]["message_id"]) == (111, 111, 7)
    member = json.loads(stub.build_inbound(chat_id="-222", sender_id="111", **reply).body)["message"]
    assert (member["chat"]["id"], member["from"]["id"]) == (-222, 111)
    tapped = json.loads(stub.build_callback_query(chat_id="-222", sender_id="111", **tap).body)["callback_query"]
    assert (tapped["message"]["chat"]["id"], tapped["from"]["id"]) == (-222, 111)


def test_fake_telegram_builds_a_change_of_a_persons_reactions() -> None:
    stub = FakeTelegram()
    fire, heart = {"type": "emoji", "emoji": "🔥"}, {"type": "emoji", "emoji": "❤"}
    change = {"secret": "s", "message_id": 7, "old": [fire], "new": [heart]}

    alone = stub.build_message_reaction(chat_id="111", update_id=42, **change)
    assert alone.headers["X-Telegram-Bot-Api-Secret-Token"] == "s"
    update = json.loads(alone.body)
    reaction = update["message_reaction"]
    assert (update["update_id"], reaction["message_id"]) == (42, 7)
    assert (reaction["chat"]["id"], reaction["user"]["id"]) == (111, 111)
    assert (reaction["old_reaction"], reaction["new_reaction"]) == ([fire], [heart])
    member = json.loads(stub.build_message_reaction(chat_id="-222", sender_id="111", **change).body)
    assert (member["message_reaction"]["chat"]["id"], member["message_reaction"]["user"]["id"]) == (-222, 111)


async def test_fake_telegram_takes_a_reaction_and_answers_a_set_refusal() -> None:
    stub = FakeTelegram()
    stub.start()
    refusal = {"ok": False, "error_code": 400, "description": "refused"}
    stub.calls.answers["setMessageReaction", "gone"] = VendorAnswer(refusal, 400)
    reaction = {"chat_id": "111", "message_id": 7, "reaction": [{"type": "emoji", "emoji": "🔥"}]}
    try:
        async with httpx.AsyncClient(base_url=stub.api_base_url, timeout=5.0) as client:
            taken = await client.post("/botTKN/setMessageReaction", json=reaction)
            refused = await client.post("/botgone/setMessageReaction", json=reaction)
        assert taken.json() == {"ok": True, "result": True}
        assert (refused.status_code, refused.json()) == (400, refusal)
        assert [(call.credential, call.payload) for call in stub.calls.named("setMessageReaction")] == [
            ("TKN", reaction),
            ("gone", reaction),
        ]
        assert stub.sent == []
    finally:
        stub.stop()


async def test_fake_telegram_records_the_bot_each_file_is_fetched_as() -> None:
    stub = FakeTelegram()
    stub.start()
    stub.media["photo-1"] = MediaBlob(body=TINY_PNG, content_type="image/png")
    try:
        async with httpx.AsyncClient(base_url=stub.api_base_url, timeout=5.0) as client:
            found = await client.post("/botTKN/getFile", json={"file_id": "photo-1"})
            fetched = await client.get(f"/file/botTKN/{found.json()['result']['file_path']}")
        assert fetched.content == TINY_PNG
        assert [(call.name, call.credential) for call in stub.calls.made] == [
            ("getFile", "TKN"),
            ("downloadFile", "TKN"),
        ]
    finally:
        stub.stop()


def test_fake_telegram_builds_the_manager_bots_updates() -> None:
    stub = FakeTelegram()
    opened = stub.build_manager_start(secret="s", chat_id="111", ticket="tick-1")
    created = stub.build_managed_bot_created(secret="s", chat_id="111", bot_id="77", username="acme_bot")

    assert opened.headers["X-Telegram-Bot-Api-Secret-Token"] == "s"
    assert json.loads(opened.body)["message"]["text"] == "/start tick-1"
    message = json.loads(created.body)["message"]
    assert message["chat"]["id"] == 111
    bot = message["managed_bot_created"]["bot"]
    assert (bot["id"], bot["username"]) == (77, "acme_bot")


async def test_a_refused_send_is_recorded_as_a_call_and_never_as_a_message() -> None:
    telegram, slack, twilio, whatsapp = FakeTelegram(), FakeSlack(), FakeTwilio(), FakeWhatsApp()
    bearer = {"Authorization": "Bearer gone"}
    refusal = VendorAnswer({"refused": True}, status=400)
    sends: list[tuple[Any, str, str, dict[str, Any]]] = [
        (telegram, "sendMessage", "/botgone/sendMessage", {"json": {"chat_id": "1", "text": "hi"}}),
        (telegram, "sendPhoto", "/botgone/sendPhoto", {"files": {"photo": ("p.png", TINY_PNG, "image/png")}}),
        (telegram, "sendLocation", "/botgone/sendLocation", {"json": {"chat_id": "1"}}),
        (telegram, "sendVenue", "/botgone/sendVenue", {"json": {"chat_id": "1"}}),
        (slack, "chat.postMessage", "/chat.postMessage", {"json": {"channel": "C1"}, "headers": bearer}),
        (slack, "chat.postEphemeral", "/chat.postEphemeral", {"json": {"channel": "C1"}, "headers": bearer}),
        (slack, "views.open", "/views.open", {"json": {"view": {}}, "headers": bearer}),
        (slack, "views.update", "/views.update", {"json": {"view": {}}, "headers": bearer}),
        (slack, "reactions.add", "/reactions.add", {"json": {"channel": "C1"}, "headers": bearer}),
        (twilio, "Messages", "/Accounts/AC1/Messages.json", {"data": {"Body": "hi"}, "auth": ("AC1", "gone")}),
        (whatsapp, "messages", "/PN-1/messages", {"json": {"to": "1", "type": "text"}, "headers": bearer}),
    ]
    stubs = (telegram, slack, twilio, whatsapp)
    for stub in stubs:
        stub.start()
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            for stub, name, path, request in sends:
                stub.calls.answers[name, "gone"] = refusal
                response = await client.post(f"{stub.api_base_url}{path}", **request)
                assert (response.status_code, response.json()) == (400, {"refused": True}), name
                assert len(stub.calls.named(name, "gone")) == 1, name
        taken = [telegram.sent, slack.posts, slack.ephemerals, slack.views, slack.view_updates, slack.reactions]
        assert [*taken, twilio.messages, whatsapp.sent] == [[]] * 8
    finally:
        for stub in stubs:
            stub.stop()


async def test_fake_slack_records_mints_and_fails_loud() -> None:
    stub = FakeSlack()
    stub.start()
    try:
        async with httpx.AsyncClient(base_url=stub.api_base_url, timeout=5.0) as client:
            first = await client.post("/chat.postMessage", json={"channel": "C1", "text": "hi"})
            second = await client.post("/chat.postMessage", json={"channel": "C1", "text": "yo"})
            assert first.status_code == 200
            assert first.json()["ok"] is True
            assert first.json()["ts"] != second.json()["ts"]  # distinct minted thread anchors
            assert [r["text"] for r in stub.posts] == ["hi", "yo"]
            # Any unforeseen Slack Web API call is a loud 500.
            unscripted = await client.post(f"http://{stub.host}:{stub.port}/api/conversations.list")
            assert unscripted.status_code == 500
        stub.reset()
        assert stub.posts == []
    finally:
        stub.stop()


async def test_fake_slack_names_each_view_and_keeps_who_an_ephemeral_is_for() -> None:
    stub = FakeSlack()
    stub.start()
    try:
        async with httpx.AsyncClient(base_url=stub.api_base_url, timeout=5.0) as client:
            opened = [
                (await client.post("/views.open", json={"trigger_id": "t", "view": {"type": "modal"}})).json()
                for _ in range(2)
            ]
            ids = [answer["view"]["id"] for answer in opened]
            assert len(set(ids)) == 2
            assert stub.views == [{"type": "modal", "id": view_id} for view_id in ids]

            await client.post("/views.update", json={"view_id": ids[0], "view": {"type": "modal"}})
            assert stub.view_updates == [{"view_id": ids[0], "view": {"type": "modal"}}]

            shown = await client.post("/chat.postEphemeral", json={"channel": "C1", "user": "U1", "text": "hi"})
            assert shown.json()["ok"] is True
            assert [(row["channel"], row["user"], row["text"]) for row in stub.ephemerals] == [("C1", "U1", "hi")]
            assert stub.posts == []
    finally:
        stub.stop()


async def test_fake_slack_keeps_the_reaction_put_on_a_message() -> None:
    stub = FakeSlack()
    stub.start()
    put = {"channel": "C1", "name": "eyes", "timestamp": "1.0"}
    try:
        async with httpx.AsyncClient(base_url=stub.api_base_url, timeout=5.0) as client:
            answer = await client.post("/reactions.add", json=put, headers={"Authorization": "Bearer xoxb-1"})
        assert answer.json() == {"ok": True}
        assert stub.reactions == [{"token": "xoxb-1", **put}]
        stub.reset()
        assert stub.reactions == []
    finally:
        stub.stop()


async def test_fake_slack_answers_a_person_and_a_file() -> None:
    stub = FakeSlack()
    stub.start()
    bearer = {"Authorization": "Bearer xoxb-1"}
    try:
        async with httpx.AsyncClient(base_url=stub.api_base_url, headers=bearer, timeout=5.0) as client:
            assert (await client.get("/users.info", params={"user": "U1"})).json() == {"ok": True, "user": {"id": "U1"}}
            named = {"ok": True, "user": {"id": "U1", "tz": "Europe/Paris"}}
            stub.calls.answers["users.info", "xoxb-1"] = VendorAnswer(named)
            assert (await client.get("/users.info", params={"user": "U1"})).json() == named

            stub.files["F1"] = {"name": "a.png", "url_private": stub.download_url("a")}
            found = (await client.get("/files.info", params={"file": "F1"})).json()
            assert (found["file"]["id"], found["file"]["name"]) == ("F1", "a.png")
            missing = (await client.get("/files.info", params={"file": "F2"})).json()
            assert missing == {"ok": False, "error": "file_not_found"}
        assert [call.payload for call in stub.calls.named("files.info", "xoxb-1")] == [{"file": "F1"}, {"file": "F2"}]
    finally:
        stub.stop()


async def test_fake_slack_gives_a_file_to_its_own_workspaces_token_alone() -> None:
    stub = FakeSlack()
    stub.start()
    stub.workspaces["xoxb-2"] = {"team_id": "T2", "team": "Acme", "user_id": "U2"}
    stub.media.update({ref: MediaBlob(body=TINY_PNG, content_type="image/png") for ref in ("first", "second")})
    stub.media_teams["second"] = "T2"
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:

            async def status(ref: str, token: str | None) -> int:
                headers = {} if token is None else {"Authorization": f"Bearer {token}"}
                return (await client.get(stub.download_url(ref), headers=headers)).status_code

            assert [await status("first", token) for token in ("xoxb-1", "xoxb-2", None)] == [200, 302, 302]
            assert [await status("second", token) for token in ("xoxb-1", "xoxb-2", None)] == [302, 200, 302]
    finally:
        stub.stop()


def test_fake_slack_delivers_each_event_to_an_installation() -> None:
    stub = FakeSlack()
    text: dict[str, Any] = {"signing_secret": "s", "channel": "C1", "event_id": "Ev1"}
    default = json.loads(stub.build_inbound(**text, thread_ts="1.0", text="hi").body)
    assert default["authorizations"][0]["team_id"] == SLACK_TEAM
    message = json.loads(stub.build_inbound(**text, thread_ts="1.0", text="hi", team_id="T2").body)
    shared = json.loads(stub.build_inbound_files(**text, files=[{"id": "F1"}], team_id="T2").body)
    assert [body["authorizations"][0]["team_id"] for body in (message, shared)] == ["T2", "T2"]
    assert [body["team_id"] for body in (message, shared)] == ["T2", "T2"]
    put = json.loads(
        stub.build_reaction("reaction_added", **text, message_ts="1.0", reaction="eyes", team_id="T2").body
    )
    assert (put["team_id"], put["authorizations"][0]["team_id"]) == ("T2", "T2")
    assert (put["event"]["type"], put["event"]["reaction"]) == ("reaction_added", "eyes")
    assert put["event"]["item"] == {"type": "message", "channel": "C1", "ts": "1.0"}

    # In a shared channel the message's own workspace is another than the installation's.
    outside: dict[str, Any] = {**text, "team_id": "T2", "occurred_in": "T3"}
    message = json.loads(stub.build_inbound(**outside, thread_ts="1.0", text="hi").body)
    shared = json.loads(stub.build_inbound_files(**outside, files=[{"id": "F1"}]).body)
    assert [body["authorizations"][0]["team_id"] for body in (message, shared)] == ["T2", "T2"]
    assert [body["team_id"] for body in (message, shared)] == ["T3", "T3"]

    tap = stub.build_interactive(signing_secret="s", payload={"type": "block_actions"}, team_id="T2")
    assert json.loads(parse_qs(tap.body.decode())["payload"][0]) == {"type": "block_actions", "team": {"id": "T2"}}

    revoked = json.loads(stub.build_tokens_revoked(signing_secret="s", team_id="T2").body)
    assert revoked["team_id"] == "T2"
    assert revoked["event"] == {"type": "tokens_revoked", "tokens": {"oauth": [], "bot": [SLACK_BOT_USER]}}
    assert "authorizations" not in revoked


async def test_fake_slack_names_the_workspace_of_the_message_or_view_a_person_acts_on() -> None:
    stub = FakeSlack()
    stub.start()
    stub.workspaces["xoxb-2"] = {"team_id": "T2", "team": "Acme", "user_id": "U2"}

    def team(payload: dict[str, Any]) -> str:
        signed = stub.build_interactive(signing_secret="s", payload=payload)
        return json.loads(parse_qs(signed.body.decode())["payload"][0])["team"]["id"]

    try:
        async with httpx.AsyncClient(base_url=stub.api_base_url, timeout=5.0) as client:
            for token, workspace in (("xoxb-1", SLACK_TEAM), ("xoxb-2", "T2")):
                bearer = {"Authorization": f"Bearer {token}"}
                posted = await client.post("/chat.postMessage", json={"channel": "C1", "text": "hi"}, headers=bearer)
                opened = await client.post("/views.open", json={"view": {"type": "modal"}}, headers=bearer)
                assert team({"container": {"message_ts": posted.json()["ts"]}}) == workspace
                assert team({"view": {"id": opened.json()["view"]["id"]}}) == workspace
    finally:
        stub.stop()


def test_fake_slack_carries_a_message_its_thread_blocks_and_attachments() -> None:
    stub = FakeSlack()
    sent: dict[str, Any] = {"signing_secret": "s", "channel": "C1", "event_id": "Ev1"}
    attachments = [{"is_share": True, "text": "shared"}]
    blocks = [{"type": "rich_text", "elements": []}]

    message = json.loads(stub.build_inbound(**sent, thread_ts="1.0", text="hi", blocks=blocks).body)["event"]
    assert message["blocks"] == blocks
    assert "blocks" not in json.loads(stub.build_inbound(**sent, thread_ts="1.0", text="hi").body)["event"]

    files = [{"id": "F1"}]
    reply = json.loads(stub.build_inbound_files(**sent, files=files, thread_ts="1.0", attachments=attachments).body)[
        "event"
    ]
    assert (reply["files"], reply["thread_ts"], reply["attachments"]) == (files, "1.0", attachments)
    alone = json.loads(stub.build_inbound_files(**sent, files=files).body)["event"]
    assert {"thread_ts", "attachments", "text"}.isdisjoint(alone)


async def test_fake_twilio_records_mints_and_fails_loud() -> None:
    stub = FakeTwilio()
    stub.start()
    try:
        async with httpx.AsyncClient(base_url=stub.api_base_url, timeout=5.0) as client:
            first = await client.post("/Accounts/AC1/Messages.json", data={"To": "+1", "From": "+2", "Body": "hi"})
            # An MMS send attaches each image as a repeated ``MediaUrl`` form field; the stub
            # keeps every attachment (not just the last) so a media notify can be asserted.
            second = await client.post(
                "/Accounts/AC1/Messages.json",
                data={"To": "+1", "From": "+2", "Body": "yo", "MediaUrl": ["https://x/a.jpg", "https://x/b.jpg"]},
                auth=("AC1", "key"),
            )
            assert first.status_code == 201
            assert first.json()["sid"] != second.json()["sid"]  # distinct minted MessageSids
            assert [r["body"] for r in stub.messages] == ["hi", "yo"]
            assert stub.messages[0]["media_urls"] == []
            assert stub.messages[0]["status_callback"] is None
            assert stub.messages[1]["auth_token"] == "key"
            assert stub.messages[1]["media_urls"] == ["https://x/a.jpg", "https://x/b.jpg"]
            assert (await client.get("/Accounts/AC1/Messages.json")).status_code == 500
        stub.reset()
        assert stub.messages == []
    finally:
        stub.stop()


async def test_fake_twilio_lists_reads_and_points_an_accounts_numbers() -> None:
    stub = FakeTwilio()
    stub.start()
    try:
        numbers = [stub.add_number("AC1", f"+1555000{index}") for index in range(3)]
        stub.add_number("AC2", "+15550009")
        path = f"/Accounts/AC1/IncomingPhoneNumbers/{numbers[2]['sid']}.json"
        async with httpx.AsyncClient(base_url=stub.api_base_url, timeout=5.0, auth=("AC1", "key")) as client:
            first = (await client.get("/Accounts/AC1/IncomingPhoneNumbers.json")).json()
            last = (await client.get(first["next_page_uri"])).json()
            assert first["incoming_phone_numbers"] + last["incoming_phone_numbers"] == numbers
            assert last["next_page_uri"] is None
            pointed = await client.post(path, data={"SmsUrl": "https://acme.example/sms"})
            assert pointed.json()["sms_url"] == "https://acme.example/sms"
            assert (await client.get(path)).json() == pointed.json()
            assert (await client.get("/Accounts/AC2/IncomingPhoneNumbers/PN0.json")).status_code == 404
        calls = stub.calls.named("IncomingPhoneNumbers", "key")
        assert [call.payload["account_sid"] for call in calls] == ["AC1"] * 4 + ["AC2"]
        assert calls[2].payload["SmsUrl"] == "https://acme.example/sms"
        stub.reset()
        assert stub.numbers == {}
    finally:
        stub.stop()


def _sentinel() -> StackResources:
    return never_booted_resources(
        telegram_api_base_url=UNSERVED_URL,
        slack_api_base_url=f"{UNSERVED_URL}/api",
        twilio_api_base_url=UNSERVED_URL,
        # A fully-allocated stack carries a per-stack broker_url; the celery
        # backend variant's feature_env reads it. This sentinel renders the
        # manifest only (it never connects), so a placeholder AMQP vhost URL
        # completes it across every backend variant.
        broker_url=UNSERVED_BROKER_URL,
    )


async def test_fake_whatsapp_echoes_a_number_by_its_digits_and_an_id_as_a_user() -> None:
    stub = FakeWhatsApp()
    stub.start()
    try:
        async with httpx.AsyncClient(base_url=stub.api_base_url, timeout=5.0) as client:
            text = {"type": "text", "text": {"body": "hi"}}
            number = await client.post("/PN-1/messages", json={"to": "+1 (555) 000-1", **text})
            person = await client.post("/PN-1/messages", json={"recipient": "US.abc1", **text})
            read = await client.post("/PN-1/messages", json={"status": "read", "message_id": "wamid.in"})
            stub.respelled["15550002"] = "1555002"
            other = await client.post("/PN-1/messages", json={"to": "+1 555 0002", **text})
        assert other.json()["contacts"] == [{"input": "+1 555 0002", "wa_id": "1555002"}]
        assert number.json()["contacts"] == [{"input": "+1 (555) 000-1", "wa_id": "15550001"}]
        assert person.json()["contacts"] == [{"input": "US.abc1", "user_id": "US.abc1"}]
        assert read.json() == {"success": True}
        assert [(row["to"], row["recipient"]) for row in stub.sent] == [
            ("+1 (555) 000-1", None),
            (None, "US.abc1"),
            ("+1 555 0002", None),
        ]
        assert len(stub.calls.named("messages")) == 4
    finally:
        stub.stop()


def test_fake_whatsapp_builds_a_withheld_number_and_an_account_event() -> None:
    stub = FakeWhatsApp()
    sender: dict[str, Any] = {"app_secret": "s", "phone_number_id": "PN-1", "text": "hi"}
    error: dict[str, Any] = {"app_secret": "s", "phone_number_id": "PN-1", "code": 131051, "title": "Unsupported"}
    for inbound in (
        stub.build_inbound(**sender, from_user_id="US.abc1"),
        stub.build_inbound_error(**error, from_user_id="US.abc1"),
    ):
        (message,) = json.loads(inbound.body)["entry"][0]["changes"][0]["value"]["messages"]
        assert message["from_user_id"] == "US.abc1"
        assert "from" not in message
    known = json.loads(stub.build_inbound(**sender, wa_id="15550001").body)
    (message,) = known["entry"][0]["changes"][0]["value"]["messages"]
    assert message["from"] == "15550001"
    assert "from_user_id" not in message

    event = {"event": "DISABLED_UPDATE", "ban_info": {"waba_ban_state": "DISABLE"}}
    update = stub.build_account_update(app_secret="s", waba_id="WABA-1", value=event)
    tampered = stub.build_account_update(app_secret="s", waba_id="WABA-1", value=event, valid=False)
    (entry,) = json.loads(update.body)["entry"]
    assert entry == {"id": "WABA-1", "changes": [{"field": "account_update", "value": event}]}
    assert update.body == tampered.body
    assert update.headers["X-Hub-Signature-256"] != tampered.headers["X-Hub-Signature-256"]


def test_fake_whatsapp_builds_a_reaction_and_its_removal() -> None:
    stub = FakeWhatsApp()
    reacted: dict[str, Any] = {"app_secret": "s", "phone_number_id": "PN-1", "message_id": "wamid.on"}

    put = stub.build_inbound_reaction(**reacted, wa_id="15550001", emoji="👍", wamid="wamid.put")
    taken_off = stub.build_inbound_reaction(**reacted, from_user_id="US.abc1", emoji=None)

    (message,) = json.loads(put.body)["entry"][0]["changes"][0]["value"]["messages"]
    assert (message["id"], message["type"], message["from"]) == ("wamid.put", "reaction", "15550001")
    assert message["reaction"] == {"message_id": "wamid.on", "emoji": "👍"}
    (message,) = json.loads(taken_off.body)["entry"][0]["changes"][0]["value"]["messages"]
    assert message["from_user_id"] == "US.abc1"
    assert "from" not in message
    assert message["reaction"] == {"message_id": "wamid.on"}


async def test_fake_whatsapp_records_a_reaction_and_reports_it_never_delivered() -> None:
    stub = FakeWhatsApp()
    # Nothing answers at the door, so each receipt posted is kept as a failure that names its wamid.
    stub.receipts.door = ReceiptDoor(UNSERVED_URL, "s")
    reaction = {"to": "15550001", "type": "reaction", "reaction": {"message_id": "wamid.on", "emoji": "👍"}}
    stub.start()
    try:
        async with httpx.AsyncClient(base_url=stub.api_base_url, timeout=5.0) as client:
            assert (await client.post("/PN-1/messages", json=reaction)).status_code == 200
            text = await client.post("/PN-1/messages", json={"to": "15550001", "type": "text", "text": {"body": "hi"}})

        async def refused() -> list[str] | None:
            return stub.receipts.drain_failures() or None

        (failure,) = await wait_for_async(refused, deadline=5.0, message="the text's receipt was not posted")
    finally:
        stub.stop()
    assert text.json()["messages"][0]["id"] in failure
    assert [row["payload"] for row in stub.payloads_matching("wamid.on")] == [reaction]


def test_fake_whatsapp_batches_posts_by_account_and_number() -> None:
    stub = FakeWhatsApp()

    def text(number: str, wamid: str) -> SignedInbound:
        return stub.build_inbound(app_secret="s", phone_number_id=number, wa_id="1555", text=wamid, wamid=wamid)

    status = stub.build_status(app_secret="s", phone_number_id="PN-3", wamid="out", status="delivered")
    accounts = [[text("PN-1", "a")], [text("PN-2", "b"), status, text("PN-3", "c"), text("PN-3", "d")]]

    batch = stub.build_batch(accounts, app_secret="s")

    carried = [
        [
            (
                change["field"],
                change["value"]["metadata"]["phone_number_id"],
                [message["id"] for message in change["value"].get("messages", [])],
                [status["id"] for status in change["value"].get("statuses", [])],
            )
            for change in entry["changes"]
        ]
        for entry in json.loads(batch.body)["entry"]
    ]
    assert carried == [
        [("messages", "PN-1", ["a"], [])],
        [("messages", "PN-2", ["b"], []), ("messages", "PN-3", ["c", "d"], ["out"])],
    ]
    digest = hmac.new(b"s", batch.body, hashlib.sha256).hexdigest()
    assert batch.headers["X-Hub-Signature-256"] == f"sha256={digest}"


async def test_fake_whatsapp_lists_flows_with_their_status() -> None:
    # The flow list a form delivery reads on a cache miss reflects the stub's own record:
    # each created flow of that WABA, PUBLISHED once its publish landed, else DRAFT, on one
    # last page (no ``paging.next``).
    bearer = {"Authorization": "Bearer tok"}
    stub = FakeWhatsApp()
    stub.start()
    try:
        async with httpx.AsyncClient(base_url=stub.api_base_url, timeout=5.0) as client:
            empty = await client.get("/WABA-1/flows")
            assert empty.status_code == 200
            assert empty.json() == {"data": [], "paging": {"cursors": {}}}

            draft = (await client.post("/WABA-1/flows", json={"name": "tai42-form-a", "flow_json": "{}"})).json()["id"]
            live = (await client.post("/WABA-1/flows", json={"name": "tai42-form-b", "flow_json": "{}"})).json()["id"]
            await client.post("/WABA-2/flows", json={"name": "tai42-form-c", "flow_json": "{}"})
            assert (await client.post(f"/{live}/publish", json={}, headers=bearer)).status_code == 200
            assert [call.payload for call in stub.calls.named("publish_flow", "tok")] == [{"flow_id": live}]

            listed = (await client.get("/WABA-1/flows")).json()
            assert [(item["id"], item["name"], item["status"]) for item in listed["data"]] == [
                (draft, "tai42-form-a", "DRAFT"),
                (live, "tai42-form-b", "PUBLISHED"),
            ]
            assert "next" not in listed["paging"]
            assert listed["paging"]["cursors"]["after"]

        stub.reset()
        assert stub.flows == []
        assert stub.published_flows == []
    finally:
        stub.stop()


def test_channel_modules_render_per_profile() -> None:
    variants = resolve_variants(HarnessSettings())
    # The channel profile carries its four medium plugins plus the form-capturing stub
    # channel that proves a delivered form's prefilled values and pages.
    channel = build_channel_stack(_sentinel(), variants)
    assert channel.manifest["channel_modules"] == [
        "tai42_channel_telegram.register",
        "tai42_channel_slack.register",
        "tai42_channel_twilio.register",
        "tai42_channel_web.register",
        "tai42_e2e_fixtures.stub_form_channel",
    ]
    # The auth profile carries the deliver-only stub channel: its channel-delivered
    # ask pin needs a registered channel, but no real medium plugin.
    auth = build_auth_stack(_sentinel(), variants)
    assert auth.manifest["channel_modules"] == ["tai42_e2e_fixtures.stub_channel"]
    # A bare profile omits the key entirely (the SUT's contract manifest defaults it
    # to []), so a non-interactions stack loads no channel plugins at all.
    assert "channel_modules" not in build_bare_stack(_sentinel(), variants).manifest


def test_fake_whatsapp_encrypts_a_flow_request_the_plugin_decrypts_and_reads_its_reply() -> None:
    # The stub's request encryption and reply decryption are the vendor's: the plugin's own
    # Flow crypto decrypts the request and encrypts the reply the stub then reads.
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from tai42_channel_whatsapp.flow_crypto import decrypt_request, encrypt_response

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()
    fake = FakeWhatsApp()
    payload = {"version": "3.0", "action": "data_exchange", "flow_token": "t-1", "data": {"a": "b"}}
    exchange = fake.build_flow_exchange(app_secret="secret", private_key_pem=pem, payload=payload)
    assert exchange.inbound.headers["X-Hub-Signature-256"].startswith("sha256=")
    request, aes_key, iv = decrypt_request(json.loads(exchange.inbound.body), key)
    assert request == payload
    reply = encrypt_response({"screen": "SCREEN_A", "data": {}}, aes_key, iv)
    assert fake.decrypt_flow_response(reply.encode(), exchange) == {"screen": "SCREEN_A", "data": {}}
