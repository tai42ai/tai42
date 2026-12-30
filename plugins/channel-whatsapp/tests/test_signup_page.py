"""The sign-up page: its words, what it launches Meta's dialog with, and that it carries no secret."""

from __future__ import annotations

from urllib.parse import urlencode

import pytest
from starlette.responses import Response
from tai42_contract.app import tai42_app
from tai42_kit.page_style import THEMED_PAGE_STYLE
from tai42_kit.settings import reset_all_settings

import tai42_channel_whatsapp.signup_page  # noqa: F401  (route registration side-effect)

from .conftest import APP_SECRET, VERIFY_TOKEN, _StubApp, build_request, route_at

_QUERY = {"state": "flow-state-1", "operation": "connect"}


@pytest.fixture(autouse=True)
def _env(whatsapp_env: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CHANNEL_WHATSAPP_APP_ID", "app-1")
    monkeypatch.setenv("CHANNEL_WHATSAPP_SIGNUP_CONFIG_ID", 'config-"1"')
    reset_all_settings()


async def _open(stub_app: _StubApp) -> Response:
    return await route_at(stub_app, "/signup").handler(
        build_request(method="GET", path="/signup", query=urlencode(_QUERY).encode())
    )


async def _text(stub_app: _StubApp) -> str:
    return bytes((await _open(stub_app)).body).decode()


async def test_the_page_says_what_to_do_and_offers_one_control(stub_app: _StubApp):
    page = await _text(stub_app)

    assert "<title>Connect a WhatsApp number</title>" in page
    assert (
        "<p>Sign in with Meta, pick the number and finish the dialog. The number connects to this deployment when the "
        "dialog finishes. A number still in use in the WhatsApp Business app cannot connect: take it out of the app "
        "first.</p>"
    ) in page
    assert page.count("<button") == 1
    assert ">Continue with Meta</button>" in page
    assert f"<style>{THEMED_PAGE_STYLE}</style>" in page


async def test_the_status_line_starts_empty_and_has_two_texts(stub_app: _StubApp):
    page = await _text(stub_app)

    assert '<p id="status" role="status"></p>' in page
    assert page.count("status.textContent = ") == 2
    assert 'status.textContent = "Waiting for Meta…";' in page
    assert ('status.textContent = "The connect did not finish. Start again from the Connectors screen.";') in page


async def test_the_dialog_is_launched_for_a_code_with_no_business_app_onboarding(stub_app: _StubApp):
    page = await _text(stub_app)

    assert 'data-app="app-1"' in page
    assert 'data-config="config-&quot;1&quot;"' in page
    assert 'data-version="v23.0"' in page
    assert 'response_type: "code"' in page
    assert "override_default_response_type: true" in page
    assert 'version: "v5"' in page
    assert 'features: [{ name: "whatsapp_business_app_onboarding", enabled: false }]' in page


async def test_the_page_returns_to_the_deployments_callback_page(stub_app: _StubApp):
    assert f'data-callback="{tai42_app.http.hosted_ui().oauth_callback_path}"' in await _text(stub_app)


async def test_the_page_carries_no_secret_and_nothing_of_the_request(stub_app: _StubApp):
    page = await _text(stub_app)

    for absent in (APP_SECRET, VERIFY_TOKEN, _QUERY["state"]):
        assert absent not in page


async def test_the_page_is_never_cached_or_framed(stub_app: _StubApp):
    response = await _open(stub_app)

    assert response.status_code == 200
    assert response.headers["content-type"] == "text/html; charset=utf-8"
    assert response.headers["cache-control"] == "no-store"
    assert "frame-ancestors 'none'" in response.headers["content-security-policy"]


@pytest.mark.parametrize("setting", ["CHANNEL_WHATSAPP_APP_ID", "CHANNEL_WHATSAPP_SIGNUP_CONFIG_ID"])
async def test_an_unset_setting_is_a_logged_500(
    stub_app: _StubApp, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, setting: str
):
    monkeypatch.delenv(setting)
    reset_all_settings()

    response = await _open(stub_app)

    assert response.status_code == 500
    assert setting in caplog.text
    assert setting.encode() not in bytes(response.body)
