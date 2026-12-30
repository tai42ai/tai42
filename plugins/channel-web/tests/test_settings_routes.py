"""The per-identity settings management doors (authed): read, replace and clear a web route's own settings."""

from __future__ import annotations

from typing import Any

import pytest

import tai42_channel_web.routes  # noqa: F401  (route registration side-effect)
from tai42_channel_web.store.chat_settings import get_chat_settings

from .conftest import IDENTITY, OTHER_IDENTITY, FakeRedis, _body, build_request, route_at

_SETTINGS = "/settings/{identity}"

_BODY: dict[str, Any] = {
    "page_title": "Assistant",
    "transcript_ttl_seconds": 3600,
    "transcript_max_entries": 50,
    "session_ttl_seconds": 7200,
    "max_answer_retries": 2,
    "max_attachments_per_message": 3,
    "media": {"max_video_bytes": 52428800, "image_mime_allowlist": ["image/png"]},
}


def _request(method: str, *, identity: str = IDENTITY, json_body=None):
    return build_request(method=method, path=_SETTINGS, json_body=json_body, path_params={"identity": identity})


def test_settings_doors_are_authed_with_the_pinned_action_class(stub_app):
    read = route_at(stub_app, _SETTINGS, "GET")
    assert read.authed is None
    assert read.action == "read"
    for method in ("PUT", "DELETE"):
        route = route_at(stub_app, _SETTINGS, method)
        assert route.authed is None
        assert route.action == "write"


async def test_put_then_get_round_trips_the_settings_of_that_route_alone(web_env, stub_app, fake_redis: FakeRedis):
    put = await route_at(stub_app, _SETTINGS, "PUT").handler(_request("PUT", json_body=_BODY))
    assert put.status_code == 200
    assert _body(put)["data"] == _BODY
    read = route_at(stub_app, _SETTINGS, "GET")
    got = await read.handler(_request("GET"))
    assert got.status_code == 200
    assert _body(got)["data"] == _BODY
    assert (await read.handler(_request("GET", identity=OTHER_IDENTITY))).status_code == 404


async def test_put_replaces_the_whole_object_and_answers_the_set_members_alone(
    web_env, stub_app, fake_redis: FakeRedis
):
    route = route_at(stub_app, _SETTINGS, "PUT")
    await route.handler(_request("PUT", json_body=_BODY))
    put = await route.handler(_request("PUT", json_body={"max_answer_retries": 9, "page_title": None}))
    assert _body(put)["data"] == {"max_answer_retries": 9}
    got = await route_at(stub_app, _SETTINGS, "GET").handler(_request("GET"))
    assert _body(got)["data"] == {"max_answer_retries": 9}


async def test_put_takes_a_narrower_document_list_alone_and_stores_no_more(web_env, stub_app, fake_redis: FakeRedis):
    body = {"media": {"document_mime_allowlist": ["application/pdf"]}}
    put = await route_at(stub_app, _SETTINGS, "PUT").handler(_request("PUT", json_body=body))
    assert put.status_code == 200
    assert _body(put)["data"] == body


async def test_get_answers_404_when_no_settings_are_set(web_env, stub_app, fake_redis: FakeRedis):
    resp = await route_at(stub_app, _SETTINGS, "GET").handler(_request("GET"))
    assert resp.status_code == 404
    assert _body(resp)["error"] == "no settings are set for this web route"


async def test_delete_clears_the_settings_and_404s_when_none(web_env, stub_app, fake_redis: FakeRedis):
    await route_at(stub_app, _SETTINGS, "PUT").handler(_request("PUT", json_body=_BODY))
    route = route_at(stub_app, _SETTINGS, "DELETE")
    cleared = await route.handler(_request("DELETE"))
    assert _body(cleared)["data"] == {"status": "cleared"}
    assert await get_chat_settings(IDENTITY) is None
    gone = await route.handler(_request("DELETE"))
    assert gone.status_code == 404
    assert _body(gone)["error"] == "no settings are set for this web route"


@pytest.mark.parametrize(
    ("body", "refusal"),
    [
        ({"keepalive_seconds": 5}, "Extra inputs are not permitted"),
        ({"transcript_ttl_seconds": 0}, "transcript_ttl_seconds: Input should be greater than 0"),
        ({"max_attachments_per_message": "many"}, "max_attachments_per_message: "),
        (["not", "an", "object"], "Input should be a valid dictionary"),
        ({}, "Value error, the settings set at least one value"),
        ({"page_title": None}, "Value error, the settings set at least one value"),
        ({"media": {}}, "Value error, the settings set at least one value"),
        ({"media": {"max_image_bytes": 0}}, "media.max_image_bytes: Input should be greater than 0"),
        (
            {"media": {"document_none_sniff_mime_allowlist": ["text/markdown"]}},
            "MEDIA_INGEST_DOCUMENT_NONE_SNIFF_MIME_ALLOWLIST entries must be on the document allowlist",
        ),
        (
            {"media": {"image_mime_allowlist": ["image/unknown"]}},
            "MEDIA_INGEST allowlisted image type 'image/unknown' is identifiable by neither",
        ),
    ],
)
async def test_put_outside_the_settings_model_answers_422_naming_the_member(
    web_env, stub_app, fake_redis: FakeRedis, body, refusal: str
):
    resp = await route_at(stub_app, _SETTINGS, "PUT").handler(_request("PUT", json_body=body))
    assert resp.status_code == 422
    assert _body(resp)["error"].startswith(f"invalid request body: {refusal}")
    assert await get_chat_settings(IDENTITY) is None


@pytest.mark.parametrize("method", ["GET", "PUT", "DELETE"])
async def test_settings_doors_answer_the_store_off_refusal(no_web_env, stub_app, method: str):
    resp = await route_at(stub_app, _SETTINGS, method).handler(
        _request(method, json_body=_BODY if method == "PUT" else None)
    )
    assert resp.status_code == 501
    assert _body(resp) == {
        "error": "web channel store is not configured",
        "code": "web_transcript_store_off",
    }


@pytest.mark.parametrize("method", ["GET", "PUT", "DELETE"])
async def test_settings_doors_refuse_an_unusable_identity(web_env, stub_app, fake_redis: FakeRedis, method: str):
    resp = await route_at(stub_app, _SETTINGS, method).handler(
        _request(method, identity="site:alpha", json_body=_BODY if method == "PUT" else None)
    )
    assert resp.status_code == 422
