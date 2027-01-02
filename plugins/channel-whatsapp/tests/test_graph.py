"""The Graph transport: the credential a call carries, and what a refusal tells its caller."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

import httpx
import pytest
from pydantic import SecretStr
from tai42_contract.channels import ChannelDeliveryError
from tai42_kit.clients.testing import queued_response

from tai42_channel_whatsapp.client import mark_read, send_image, send_message
from tai42_channel_whatsapp.connection import SendingNumber
from tai42_channel_whatsapp.flow_assets import create_flow, delete_flow, list_flows, publish_flow
from tai42_channel_whatsapp.graph import GraphRefusedError, send_request

from .conftest import ALLOWED_A, FakeHttpx

pytestmark = pytest.mark.usefixtures("whatsapp_env")

_URL = "https://graph.example/v1/thing"
_TOKEN = SecretStr("a-token")


async def test_a_call_with_no_token_sends_no_authorization_header(fake_httpx: FakeHttpx):
    fake_httpx.get_responses.append(queued_response(200, json={}))

    await send_request(_URL, asked="the thing", access_token=None, method="get", params={"code": "c"})

    assert fake_httpx.get_calls == [{"url": _URL, "params": {"code": "c"}, "headers": {}}]


async def test_a_call_carries_the_token_it_is_given(fake_httpx: FakeHttpx):
    fake_httpx.responses.append(queued_response(200, json={}))

    await send_request(_URL, asked="the thing", access_token=_TOKEN, method="delete")

    assert fake_httpx.calls[0]["headers"] == {"Authorization": "Bearer a-token"}


@pytest.mark.parametrize(("code", "refuses_credential"), [(0, True), (190, True), (100, False), (131047, False)])
async def test_a_refusal_names_metas_code_and_holds_its_text_apart(
    fake_httpx: FakeHttpx, code: int, refuses_credential: bool
):
    fake_httpx.responses.append(queued_response(400, json={"error": {"code": code, "message": "Meta says no"}}))

    with pytest.raises(GraphRefusedError) as refused:
        await send_request(_URL, {}, asked="the thing", access_token=_TOKEN)

    refusal = refused.value
    assert str(refusal) == f"WhatsApp rejected the thing: HTTP 400: code={code}"
    assert (refusal.code, refusal.vendor_text) == (code, "Meta says no")
    assert (refusal.refuses_credential, refusal.retryable) == (refuses_credential, False)


async def test_a_throttled_refusal_keeps_its_retry_classification(fake_httpx: FakeHttpx):
    answer = httpx.Response(
        400,
        json={"error": {"code": 130429, "message": "slow down"}},
        headers={"Retry-After": "7"},
        request=httpx.Request("POST", _URL),
    )
    fake_httpx.responses.append(answer)

    with pytest.raises(GraphRefusedError) as refused:
        await send_request(_URL, {}, asked="the thing", access_token=_TOKEN)
    assert (refused.value.retryable, refused.value.retry_after) == (True, 7)


@pytest.mark.parametrize("body", ["bad gateway", "[]", '{"error": "x"}'])
async def test_a_refusal_with_no_error_object_holds_the_answers_text_apart(fake_httpx: FakeHttpx, body: str):
    fake_httpx.responses.append(httpx.Response(502, text=body, request=httpx.Request("POST", _URL)))

    with pytest.raises(GraphRefusedError) as refused:
        await send_request(_URL, {}, asked="the thing", access_token=_TOKEN)

    refusal = refused.value
    assert (refusal.code, refusal.vendor_text, refusal.refuses_credential) == (None, body, False)
    assert str(refusal) == "WhatsApp rejected the thing: HTTP 502"
    assert refusal.retryable


async def test_a_refusal_with_no_message_holds_metas_fields_apart(fake_httpx: FakeHttpx):
    fake_httpx.responses.append(queued_response(400, json={"error": {"code": 190, "type": "OAuthException"}}))

    with pytest.raises(GraphRefusedError) as refused:
        await send_request(_URL, {}, asked="the thing", access_token=_TOKEN)

    assert refused.value.vendor_text == "code=190 type='OAuthException'"


async def test_a_call_that_gets_no_answer_is_named(fake_httpx: FakeHttpx):
    fake_httpx.responses.append(httpx.ConnectError("no route"))

    with pytest.raises(ChannelDeliveryError, match="WhatsApp: the thing failed in transport"):
        await send_request(_URL, {}, asked="the thing", access_token=_TOKEN)


@pytest.mark.parametrize(
    ("call", "asked"),
    [
        (lambda number: send_message(number, ALLOWED_A, "hi"), "the text message"),
        (lambda number: send_image(number, ALLOWED_A, "https://files.example/a.png", None), "the image message"),
        (lambda number: mark_read(number, "wamid.IN"), "the read receipt"),
        (lambda number: list_flows(number), "the flow list"),
        (lambda number: create_flow(number, "a-form", {}), "the flow create"),
        (lambda number: publish_flow(number, "flow-1"), "the flow publish"),
        (lambda number: delete_flow(number, "flow-1"), "the flow delete"),
    ],
)
async def test_a_refusal_names_the_call_meta_refused(
    fake_httpx: FakeHttpx, number: SendingNumber, call: Callable[[SendingNumber], Awaitable[object]], asked: str
):
    refusal = queued_response(400, json={"error": {"code": 100}})
    fake_httpx.responses.append(refusal)
    fake_httpx.get_responses.append(refusal)
    fake_httpx.typing_response = refusal

    with pytest.raises(GraphRefusedError) as refused:
        await call(number)

    assert str(refused.value) == f"WhatsApp rejected {asked}: HTTP 400: code=100"
