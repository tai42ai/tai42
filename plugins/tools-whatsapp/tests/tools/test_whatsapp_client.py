"""Tests for the Graph client's settings, and for the connection every tool's call acts as.

The ``_http_request`` curl seam itself is exercised end-to-end by the per-tool tests, which drive it
against a loopback stub under the ``curl_app`` fixture."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import pytest
from tai42_contract.connectors import NoCallConnectionError

from tai42_tools_whatsapp._internal.tools.whatsapp_client import WhatsAppToolsSettings, whatsapp_settings
from tai42_tools_whatsapp.tools.delete_whatsapp_template import delete_whatsapp_template
from tai42_tools_whatsapp.tools.list_whatsapp_templates import list_whatsapp_templates
from tai42_tools_whatsapp.tools.register_whatsapp_template import register_whatsapp_template
from tai42_tools_whatsapp.tools.subscribe_whatsapp_app import subscribe_whatsapp_app

_TOOL_CALLS = [
    pytest.param(
        lambda: register_whatsapp_template("n", "en_US", "UTILITY", [{"type": "BODY", "text": "x"}]),
        "message_templates",
        id="register",
    ),
    pytest.param(list_whatsapp_templates, "message_templates", id="list"),
    pytest.param(lambda: delete_whatsapp_template("n"), "message_templates", id="delete"),
    pytest.param(subscribe_whatsapp_app, "subscribed_apps", id="subscribe"),
]


def test_the_settings_hold_the_address_and_the_timeout_alone() -> None:
    assert set(WhatsAppToolsSettings.model_fields) == {"api_base_url", "http_timeout_seconds"}


def test_default_api_base_url(whatsapp_env: Callable[..., None]) -> None:
    whatsapp_env()
    assert whatsapp_settings().api_base_url == "https://graph.facebook.com/v23.0"


@pytest.mark.usefixtures("curl_app")
@pytest.mark.parametrize(("call", "edge"), _TOOL_CALLS)
def test_a_call_carries_its_connections_token_and_account(
    whatsapp_env: Callable[..., None], stub_server: Any, call: Callable[[], Any], edge: str
) -> None:
    whatsapp_env(access_token="tok-other", waba_id="WABA_2", api_base_url=stub_server.base_url)

    asyncio.run(call())

    (request,) = stub_server.requests
    assert request["path"] == f"/WABA_2/{edge}"
    assert request["headers"]["authorization"] == "Bearer tok-other"


@pytest.mark.parametrize(("call", "edge"), _TOOL_CALLS)
def test_a_call_with_no_connection_bound_is_refused(call: Callable[[], Any], edge: str) -> None:
    with pytest.raises(NoCallConnectionError):
        asyncio.run(call())
