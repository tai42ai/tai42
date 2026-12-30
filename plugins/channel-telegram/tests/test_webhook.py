"""What the plugin's two webhook doors share: the vendor's header secret and the bounded update."""

from __future__ import annotations

import json

import pytest
from starlette.responses import JSONResponse
from tai42_kit.settings import reset_all_settings

from tai42_channel_telegram.webhook import ignored, read_update, verify_webhook_secret

from .conftest import make_inbound_request

_HEADER = "X-Telegram-Bot-Api-Secret-Token"


def test_the_deployments_secret_passes():
    assert verify_webhook_secret(make_inbound_request({}, {_HEADER: "s3cret_token"})) is None


@pytest.mark.parametrize("headers", [{}, {_HEADER: "wrong"}, {_HEADER: ""}], ids=["missing", "wrong", "empty"])
def test_any_other_header_is_one_constant_401(headers: dict[str, str]):
    denied = verify_webhook_secret(make_inbound_request({}, headers))
    assert denied is not None
    assert denied.status_code == 401
    assert json.loads(bytes(denied.body)) == {"error": "verification failed"}


@pytest.mark.parametrize("configured", [None, ""], ids=["unset", "empty"])
def test_a_deployment_with_no_secret_fails_closed(configured: str | None, monkeypatch: pytest.MonkeyPatch):
    if configured is None:
        monkeypatch.delenv("CHANNEL_TELEGRAM_WEBHOOK_SECRET")
    else:
        monkeypatch.setenv("CHANNEL_TELEGRAM_WEBHOOK_SECRET", configured)
    reset_all_settings()
    refused = verify_webhook_secret(make_inbound_request({}, {_HEADER: ""}))
    assert refused is not None
    assert refused.status_code == 500


async def test_an_update_is_read_as_its_object():
    assert await read_update(make_inbound_request({"update_id": 7})) == {"update_id": 7}


@pytest.mark.parametrize("raw", [b"not json", b"\xff\xfe\x00", b"[1]"])
async def test_a_body_that_is_no_json_object_is_a_400(raw: bytes):
    refused = await read_update(make_inbound_request(raw=raw))
    assert isinstance(refused, JSONResponse)
    assert refused.status_code == 400


async def test_a_body_over_the_bound_is_a_413_and_the_rest_is_not_read():
    request = make_inbound_request(chunks=[b"x" * (1024 * 1024 + 1), b"y"])
    refused = await read_update(request)
    assert isinstance(refused, JSONResponse)
    assert refused.status_code == 413
    assert len(request.scope["_pending_body_messages"]) == 1


def test_an_update_nothing_handles_is_acked():
    acked = ignored()
    assert acked.status_code == 200
    assert json.loads(bytes(acked.body)) == {"data": {"status": "ignored"}}
