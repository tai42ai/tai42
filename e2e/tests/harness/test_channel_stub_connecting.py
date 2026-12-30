"""Harness self-tests for the calls an account is connected, probed and let go of with on the
channel-provider stubs: each is recorded under the credential it carried and answered as the vendor
answers it, and each takes the answer a test sets for one credential, no other's changed by it."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from typing import Any

import httpx
import pytest

from tai42_e2e.channel_stubs import (
    SLACK_BOT_USER,
    SLACK_TEAM,
    FakeSlack,
    FakeTelegram,
    FakeTwilio,
    FakeWhatsApp,
    MediaBlob,
    VendorAnswer,
    VendorCalls,
)
from tai42_e2e.channel_stubs.whatsapp import TEMPLATES_PER_PAGE
from tai42_e2e.started_servers import started

pytestmark = pytest.mark.needs("no-stack")

_FIELDS = "id,display_phone_number,is_on_biz_app"


@pytest.fixture
def whatsapp() -> Iterator[FakeWhatsApp]:
    yield from started(FakeWhatsApp())


@pytest.fixture
def telegram() -> Iterator[FakeTelegram]:
    yield from started(FakeTelegram())


@pytest.fixture
def slack() -> Iterator[FakeSlack]:
    yield from started(FakeSlack())


@pytest.fixture
def twilio() -> Iterator[FakeTwilio]:
    yield from started(FakeTwilio())


@pytest.fixture
async def http() -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(timeout=5.0) as client:
        yield client


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def _whatsapp_call(
    http: httpx.AsyncClient, stub: FakeWhatsApp, name: str, credential: str, *, account: str = "PN-1"
) -> httpx.Response:
    """The connecting call ``name`` as the plugin makes it, ``credential`` the code or the access token."""
    base, headers = stub.api_base_url, _bearer(credential)
    if name == "exchange":
        params = {"client_id": "app", "client_secret": "app-secret", "code": credential}
        return await http.get(f"{base}/oauth/access_token", params=params)
    if name == "number":
        return await http.get(f"{base}/{account}", params={"fields": _FIELDS}, headers=headers)
    bodies: dict[str, dict[str, Any]] = {
        "subscribed_apps": {"override_callback_uri": "https://acme.test/inbound", "verify_token": "vt"},
        "register": {"messaging_product": "whatsapp", "pin": "123456"},
        "whatsapp_business_encryption": {"business_public_key": "PEM"},
    }
    return await http.post(f"{base}/{account}/{name}", json=bodies[name], headers=headers)


async def test_whatsapp_records_and_answers_each_connecting_call(
    whatsapp: FakeWhatsApp, http: httpx.AsyncClient
) -> None:
    granted = (await _whatsapp_call(http, whatsapp, "exchange", "code-1")).json()
    token = granted["access_token"]
    for name, account in (
        ("number", "PN-1"),
        ("subscribed_apps", "WABA-1"),
        ("register", "PN-1"),
        ("whatsapp_business_encryption", "PN-1"),
    ):
        response = await _whatsapp_call(http, whatsapp, name, token, account=account)
        assert response.status_code == 200, name

    assert whatsapp.exchanges == [
        {"client_id": "app", "client_secret": "app-secret", "code": "code-1", "access_token": token}
    ]
    assert whatsapp.subscriptions == [
        {
            "token": token,
            "waba_id": "WABA-1",
            "override_callback_uri": "https://acme.test/inbound",
            "verify_token": "vt",
        }
    ]
    assert whatsapp.registrations == [{"token": token, "phone_number_id": "PN-1", "pin": "123456"}]
    assert whatsapp.public_keys == [{"token": token, "phone_number_id": "PN-1", "business_public_key": "PEM"}]
    assert [call.name for call in whatsapp.calls.made] == [
        "exchange",
        "number",
        "subscribed_apps",
        "register",
        "whatsapp_business_encryption",
    ]

    whatsapp.reset()
    assert (whatsapp.exchanges, whatsapp.subscriptions, whatsapp.registrations) == ([], [], [])
    assert whatsapp.calls.made == []


async def test_whatsapp_reads_any_number_and_the_facts_a_test_gives_one(
    whatsapp: FakeWhatsApp, http: httpx.AsyncClient
) -> None:
    whatsapp.numbers["PN-2"] = {"display_phone_number": "+1 555 0002", "is_on_biz_app": True}

    first, second = [
        (await _whatsapp_call(http, whatsapp, "number", "tok", account=account)).json() for account in ("PN-1", "PN-2")
    ]

    assert first["id"] == "PN-1"
    assert first["display_phone_number"]
    assert first["is_on_biz_app"] is False
    assert second == {"id": "PN-2", "display_phone_number": "+1 555 0002", "is_on_biz_app": True}
    # Only what is asked for is answered, the id always among it.
    probed = await http.get(f"{whatsapp.api_base_url}/PN-2", params={"fields": "id"}, headers=_bearer("tok"))
    assert probed.json() == {"id": "PN-2"}


async def test_whatsapp_serves_a_media_to_the_token_of_the_number_it_came_to_alone(
    whatsapp: FakeWhatsApp, http: httpx.AsyncClient
) -> None:
    base = whatsapp.api_base_url
    for number, token in (("PN-1", "older"), ("PN-1", "tok"), ("PN-2", "other")):
        await _whatsapp_call(http, whatsapp, "register", token, account=number)
    # A number stays registered from one test to the next.
    whatsapp.reset()
    whatsapp.media_meta["MEDIA-1"] = {"mime_type": "image/png"}
    whatsapp.media["MEDIA-1"] = MediaBlob(body=b"x", content_type="image/png")
    whatsapp.build_inbound_image(app_secret="s", phone_number_id="PN-1", wa_id="15550001", media_id="MEDIA-1")

    for token in ("other", "older"):
        for path in ("MEDIA-1", "lookaside/MEDIA-1"):
            assert (await http.get(f"{base}/{path}", headers=_bearer(token))).status_code == 401, (token, path)
    read = await http.get(f"{base}/MEDIA-1", headers=_bearer("tok"))
    assert read.json()["url"] == f"{base}/lookaside/MEDIA-1"
    assert (await http.get(read.json()["url"], headers=_bearer("tok"))).content == b"x"
    assert [(call.name, call.payload["media_id"]) for call in whatsapp.calls.made if call.credential == "tok"] == [
        ("media", "MEDIA-1"),
        ("media_download", "MEDIA-1"),
    ]
    assert (await http.get(f"{base}/MEDIA-2", headers=_bearer("tok"))).status_code == 404
    assert (await http.get(f"{base}/PN-1", params={"fields": "id"})).status_code == 401


async def test_whatsapp_answers_an_expiry_and_a_subscription_with_no_body(
    whatsapp: FakeWhatsApp, http: httpx.AsyncClient
) -> None:
    whatsapp.token_lifetimes["code-1"] = 60
    lasting, lapsing = [
        (await _whatsapp_call(http, whatsapp, "exchange", code)).json() for code in ("code-0", "code-1")
    ]
    assert "expires_in" not in lasting
    assert lapsing["expires_in"] == 60

    bare = await http.post(f"{whatsapp.api_base_url}/WABA-1/subscribed_apps", headers=_bearer("tok"))
    assert bare.json() == {"success": True}
    assert whatsapp.subscriptions == [{"token": "tok", "waba_id": "WABA-1"}]


async def test_whatsapp_holds_an_account_s_templates_and_lists_them_page_by_page(
    whatsapp: FakeWhatsApp, http: httpx.AsyncClient
) -> None:
    url = f"{whatsapp.api_base_url}/WABA-1/message_templates"
    names = [f"notice_{index}" for index in range(TEMPLATES_PER_PAGE + 1)]
    for name in names:
        body = {"name": name, "language": "en_US", "category": "UTILITY", "components": []}
        created = await http.post(url, json=body, headers=_bearer("tok"))
        assert (created.json()["status"], created.json()["category"]) == ("PENDING", "UTILITY")

    first = (await http.get(url, headers=_bearer("tok"))).json()
    last = (await http.get(first["paging"]["next"], headers=_bearer("tok"))).json()
    assert [template["name"] for template in [*first["data"], *last["data"]]] == names
    assert "paging" not in last

    deleted = await http.delete(url, params={"name": names[0]}, headers=_bearer("tok"))
    assert deleted.json() == {"success": True}
    assert [template["name"] for template in whatsapp.templates["WABA-1"]] == names[1:]
    assert len(whatsapp.calls.made) == len(names) + 3


@pytest.mark.parametrize("name", ["exchange", "number", "subscribed_apps", "register", "whatsapp_business_encryption"])
async def test_whatsapp_refuses_a_call_for_one_credential(
    whatsapp: FakeWhatsApp, http: httpx.AsyncClient, name: str
) -> None:
    error = {"error": {"code": 190, "message": "The access token expired."}}
    whatsapp.calls.answers[name, "gone"] = VendorAnswer(error, status=401)

    refused = await _whatsapp_call(http, whatsapp, name, "gone")
    other = await _whatsapp_call(http, whatsapp, name, "good")

    assert (refused.status_code, refused.json()) == (401, error)
    assert other.status_code == 200
    # A refused call is recorded as made and leaves nothing at the vendor.
    assert [call.credential for call in whatsapp.calls.named(name)] == ["gone", "good"]
    done = [*whatsapp.exchanges, *whatsapp.subscriptions, *whatsapp.registrations, *whatsapp.public_keys]
    assert len(done) == (0 if name == "number" else 1)

    del whatsapp.calls.answers[name, "gone"]
    assert (await _whatsapp_call(http, whatsapp, name, "gone")).status_code == 200


async def _telegram_call(
    http: httpx.AsyncClient, stub: FakeTelegram, token: str, method: str, body: dict[str, Any] | None = None
) -> httpx.Response:
    return await http.post(f"{stub.api_base_url}/bot{token}/{method}", json=body or {})


async def test_telegram_names_a_bot_by_its_token(telegram: FakeTelegram, http: httpx.AsyncClient) -> None:
    bot = (await _telegram_call(http, telegram, "4242:key", "getMe")).json()["result"]
    assert bot["id"] == 4242
    assert bot["username"]
    assert bot["can_manage_bots"] is False

    refused = await _telegram_call(http, telegram, "no-bot", "getMe")
    assert refused.status_code == 401
    assert refused.json() == {"ok": False, "error_code": 401, "description": "Unauthorized"}


async def test_telegram_lets_a_manager_bot_hand_a_bots_token_over(
    telegram: FakeTelegram, http: httpx.AsyncClient
) -> None:
    telegram.managed_bots["77"] = "77:key"
    manager = "1:key"

    await _telegram_call(http, telegram, manager, "setMySettings", {"can_manage_bots": True})
    assert (await _telegram_call(http, telegram, manager, "getMe")).json()["result"]["can_manage_bots"] is True
    assert (await _telegram_call(http, telegram, "2:key", "getMe")).json()["result"]["can_manage_bots"] is False

    handed = await _telegram_call(http, telegram, manager, "getManagedBotToken", {"user_id": 77})
    assert handed.json() == {"ok": True, "result": "77:key"}
    unknown = await _telegram_call(http, telegram, manager, "getManagedBotToken", {"user_id": 78})
    assert (unknown.status_code, unknown.json()["ok"]) == (400, False)


async def test_telegram_records_a_webhook_set_and_removed(telegram: FakeTelegram, http: httpx.AsyncClient) -> None:
    await _telegram_call(http, telegram, "4242:key", "setWebhook", {"url": "https://acme.test/inbound/4242"})
    assert (await _telegram_call(http, telegram, "4242:key", "deleteWebhook")).json() == {"ok": True, "result": True}

    assert telegram.webhooks == [{"token": "4242:key", "url": "https://acme.test/inbound/4242"}]
    assert [(call.name, call.credential) for call in telegram.calls.made] == [
        ("setWebhook", "4242:key"),
        ("deleteWebhook", "4242:key"),
    ]


@pytest.mark.parametrize("method", ["getMe", "setWebhook", "deleteWebhook", "setMySettings", "getManagedBotToken"])
async def test_telegram_refuses_a_call_for_one_bot(
    telegram: FakeTelegram, http: httpx.AsyncClient, method: str
) -> None:
    telegram.managed_bots["77"] = "77:key"
    error = {"ok": False, "error_code": 401, "description": "Unauthorized"}
    telegram.calls.answers[method, "1:gone"] = VendorAnswer(error, status=401)

    refused = await _telegram_call(http, telegram, "1:gone", method, {"user_id": 77})
    other = await _telegram_call(http, telegram, "2:key", method, {"user_id": 77})

    assert (refused.status_code, refused.json()) == (401, error)
    assert other.json()["ok"] is True
    assert [call.credential for call in telegram.calls.named(method)] == ["1:gone", "2:key"]
    assert [row["token"] for row in telegram.webhooks] == (["2:key"] if method == "setWebhook" else [])


async def test_slack_names_the_workspace_of_a_token(slack: FakeSlack, http: httpx.AsyncClient) -> None:
    slack.workspaces["xoxb-2"] = {"team_id": "T2", "team": "Relay", "user_id": "U2BOT"}

    first, second = [
        (await http.post(f"{slack.api_base_url}/auth.test", headers=_bearer(token))).json()
        for token in ("xoxb-1", "xoxb-2")
    ]

    assert (first["ok"], first["team_id"], first["user_id"]) == (True, SLACK_TEAM, SLACK_BOT_USER)
    assert second == {"ok": True, "team_id": "T2", "team": "Relay", "user_id": "U2BOT"}


@pytest.mark.parametrize("method", ["auth.test", "auth.revoke"])
async def test_slack_refuses_a_call_for_one_token(slack: FakeSlack, http: httpx.AsyncClient, method: str) -> None:
    slack.calls.answers[method, "xoxb-gone"] = VendorAnswer({"ok": False, "error": "token_revoked"})

    refused, other = [
        (await http.post(f"{slack.api_base_url}/{method}", headers=_bearer(token))).json()
        for token in ("xoxb-gone", "xoxb-1")
    ]

    assert refused == {"ok": False, "error": "token_revoked"}
    assert other["ok"] is True
    assert [call.credential for call in slack.calls.named(method)] == ["xoxb-gone", "xoxb-1"]


async def test_twilio_reads_an_account_and_refuses_one(twilio: FakeTwilio, http: httpx.AsyncClient) -> None:
    error = {"code": 20003, "message": "Authenticate", "status": 401}
    twilio.calls.answers["Account", "gone"] = VendorAnswer(error, status=401)

    url = f"{twilio.api_base_url}/Accounts/AC1.json"
    good = await http.get(url, auth=("AC1", "key"))
    refused = await http.get(url, auth=("AC1", "gone"))

    assert good.json()["sid"] == "AC1"
    assert (refused.status_code, refused.json()) == (401, error)
    assert [(call.credential, call.payload) for call in twilio.calls.named("Account")] == [
        ("key", {"account_sid": "AC1"}),
        ("gone", {"account_sid": "AC1"}),
    ]


def test_the_calls_of_one_name_are_read_by_credential() -> None:
    calls = VendorCalls()
    calls.take("read", "a", {"n": 1})
    calls.take("read", "b", {"n": 2})
    calls.take("write", "a", {"n": 3})

    assert [call.payload["n"] for call in calls.named("read")] == [1, 2]
    assert [call.payload["n"] for call in calls.named("read", "a")] == [1]
