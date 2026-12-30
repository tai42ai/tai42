"""The Graph transport: the credential a call carries, and what a refusal tells its caller."""

from __future__ import annotations

import httpx
import pytest
from pydantic import SecretStr
from tai42_kit.clients.testing import queued_response

from tai42_channel_whatsapp.graph import GraphRefusedError, send_request

from .conftest import FakeHttpx

pytestmark = pytest.mark.usefixtures("whatsapp_env")

_URL = "https://graph.example/v1/thing"
_TOKEN = SecretStr("a-token")


async def test_a_call_with_no_token_sends_no_authorization_header(fake_httpx: FakeHttpx):
    fake_httpx.get_responses.append(queued_response(200, json={}))

    await send_request(_URL, access_token=None, method="get", params={"code": "c"})

    assert fake_httpx.get_calls == [{"url": _URL, "params": {"code": "c"}, "headers": {}}]


async def test_a_call_carries_the_token_it_is_given(fake_httpx: FakeHttpx):
    fake_httpx.responses.append(queued_response(200, json={}))

    await send_request(_URL, access_token=_TOKEN, method="delete")

    assert fake_httpx.calls[0]["headers"] == {"Authorization": "Bearer a-token"}


@pytest.mark.parametrize(("code", "refuses_credential"), [(0, True), (190, True), (100, False), (131047, False)])
async def test_a_refusal_names_metas_code_and_text(fake_httpx: FakeHttpx, code: int, refuses_credential: bool):
    fake_httpx.responses.append(queued_response(400, json={"error": {"code": code, "message": "Meta says no"}}))

    with pytest.raises(GraphRefusedError, match=f"HTTP 400: code={code} message='Meta says no'") as refused:
        await send_request(_URL, {}, access_token=_TOKEN)

    refusal = refused.value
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
        await send_request(_URL, {}, access_token=_TOKEN)
    assert (refused.value.retryable, refused.value.retry_after) == (True, 7)


@pytest.mark.parametrize("body", ["bad gateway", "[]", '{"error": "x"}'])
async def test_a_refusal_with_no_error_object_carries_the_answers_text(fake_httpx: FakeHttpx, body: str):
    fake_httpx.responses.append(httpx.Response(502, text=body, request=httpx.Request("POST", _URL)))

    with pytest.raises(GraphRefusedError) as refused:
        await send_request(_URL, {}, access_token=_TOKEN)

    refusal = refused.value
    assert (refusal.code, refusal.vendor_text, refusal.refuses_credential) == (None, body, False)
    assert refusal.retryable
