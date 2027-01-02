"""The operator-send door's body extractor, pinned to carry the full rich-send vocabulary.

The op ``send_conversation_thread_message`` forwards ``location``/``sections``/``header``/
``footer`` into the conversation send; this asserts the HTTP door parses and forwards them
rather than dropping them, so an HTTP client's rich fields reach the op.
"""

from __future__ import annotations

import json

import pytest
from starlette.requests import Request

from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.routers.conversations import _extract_thread_message

from .._http_requests import http_request


def _make_post_request(body: dict) -> Request:
    raw = json.dumps(body).encode()
    return http_request(
        "POST",
        "/api/conversations/relay/thread/messages",
        body=raw,
        headers={"content-type": "application/json"},
        path_params={"route_name": "relay"},
        client=("1.2.3.4", 1),
    )


async def test_extractor_forwards_location_sections_header_footer():
    body = {
        "thread_id": "bridge:relay:alice",
        "text": "hi",
        "location": {"latitude": 1.0, "longitude": 2.0},
        "sections": [{"title": "group", "options": [{"kind": "reply", "text": "yes"}]}],
        "header": {"kind": "image", "url": "https://example.test/h.png"},
        "footer": "a trailing line",
    }

    extracted = await _extract_thread_message(_make_post_request(body))

    assert extracted["location"] == body["location"]
    assert extracted["sections"] == body["sections"]
    assert extracted["header"] == body["header"]
    assert extracted["footer"] == body["footer"]


async def test_extractor_defaults_rich_fields_to_none_when_absent():
    extracted = await _extract_thread_message(_make_post_request({"thread_id": "bridge:relay:alice", "text": "hi"}))

    assert extracted["location"] is None
    assert extracted["sections"] is None
    assert extracted["header"] is None
    assert extracted["footer"] is None


async def test_options_that_are_no_list_are_refused_with_the_shape_the_door_takes():
    body = {"thread_id": "bridge:relay:alice", "text": "hi", "options": "yes"}

    with pytest.raises(BadRequestError, match=r"^options must be a list of option objects or absent$"):
        await _extract_thread_message(_make_post_request(body))
