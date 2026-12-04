"""The routes' shared JSON body parse and error reply."""

from __future__ import annotations

import json

from pydantic import BaseModel
from starlette.requests import Request
from starlette.types import Message

from tai42_accounts_postgres.route_json import json_error, parse_json_body


class _Body(BaseModel):
    name: str


def _request(body: bytes) -> Request:
    async def receive() -> Message:
        return {"type": "http.request", "body": body, "more_body": False}

    return Request({"type": "http", "method": "POST", "headers": []}, receive)


def test_json_error_carries_the_message_and_status() -> None:
    reply = json_error("nope", 409)
    assert reply.status_code == 409
    assert json.loads(bytes(reply.body)) == {"error": "nope"}


async def test_a_valid_body_parses_to_the_model() -> None:
    body, error = await parse_json_body(_request(b'{"name": "alice"}'), _Body)
    assert body == _Body(name="alice")
    assert error is None


async def test_a_body_that_is_not_json_answers_400() -> None:
    body, error = await parse_json_body(_request(b"{not json"), _Body)
    assert body is None
    assert error is not None
    assert error.status_code == 400
    assert json.loads(bytes(error.body)) == {"error": "invalid JSON body"}


async def test_a_body_that_does_not_validate_answers_422() -> None:
    body, error = await parse_json_body(_request(b'{"name": 7}'), _Body)
    assert body is None
    assert error is not None
    assert error.status_code == 422
    assert json.loads(bytes(error.body)) == {"error": "invalid request body"}
