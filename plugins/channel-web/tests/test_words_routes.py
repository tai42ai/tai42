"""The per-identity words management doors (authed): read, replace and clear a web route's words."""

from __future__ import annotations

import pytest

import tai42_channel_web.routes  # noqa: F401  (route registration side-effect)
from tai42_channel_web.store.words import get_words

from .conftest import IDENTITY, FakeRedis, _body, build_request, route_at

_WORDS = "/words/{identity}"

_BODY = {
    "page": {"entry_refused": {"heading": "Members only", "text": "Use the link from your invitation."}},
    "transport": {"busy": "Hold on a moment.", "too_long": "{subject} is over the limit."},
}


def _request(method: str, *, identity: str = IDENTITY, json_body=None):
    return build_request(method=method, path=_WORDS, json_body=json_body, path_params={"identity": identity})


def test_words_doors_are_authed_with_the_pinned_action_class(stub_app):
    read = route_at(stub_app, _WORDS, "GET")
    assert read.authed is None
    assert read.action == "read"
    for method in ("PUT", "DELETE"):
        route = route_at(stub_app, _WORDS, method)
        assert route.authed is None
        assert route.action == "write"


async def test_put_then_get_round_trips_the_words(web_env, stub_app, fake_redis: FakeRedis):
    put = await route_at(stub_app, _WORDS, "PUT").handler(_request("PUT", json_body=_BODY))
    assert put.status_code == 200
    assert _body(put)["data"] == _BODY
    got = await route_at(stub_app, _WORDS, "GET").handler(_request("GET"))
    assert got.status_code == 200
    assert _body(got)["data"] == _BODY


async def test_put_replaces_the_whole_object(web_env, stub_app, fake_redis: FakeRedis):
    route = route_at(stub_app, _WORDS, "PUT")
    await route.handler(_request("PUT", json_body=_BODY))
    await route.handler(_request("PUT", json_body={"transport": {"failed": "That did not go through."}}))
    got = await route_at(stub_app, _WORDS, "GET").handler(_request("GET"))
    assert _body(got)["data"] == {"transport": {"failed": "That did not go through."}}


async def test_get_answers_404_when_no_words_are_set(web_env, stub_app, fake_redis: FakeRedis):
    resp = await route_at(stub_app, _WORDS, "GET").handler(_request("GET"))
    assert resp.status_code == 404
    assert _body(resp)["error"] == "no words are set for this web route"


async def test_delete_clears_the_words_and_404s_when_none(web_env, stub_app, fake_redis: FakeRedis):
    await route_at(stub_app, _WORDS, "PUT").handler(_request("PUT", json_body=_BODY))
    route = route_at(stub_app, _WORDS, "DELETE")
    cleared = await route.handler(_request("DELETE"))
    assert _body(cleared)["data"] == {"status": "cleared"}
    assert await get_words(IDENTITY) is None
    gone = await route.handler(_request("DELETE"))
    assert gone.status_code == 404


@pytest.mark.parametrize(
    ("body", "refusal"),
    [
        ({"transport": {"no_such_sentence": "x"}}, "transport: Extra inputs are not permitted"),
        ({"transport": {"busy": "   "}}, "transport.busy: "),
        ({"page": {"link_invalid": {"title": "x"}}}, "page.link_invalid: Extra inputs are not permitted"),
        ({"colour": "blue"}, "Extra inputs are not permitted"),
        (["not", "an", "object"], "Input should be a valid dictionary"),
        ({}, "Value error, "),
        ({"page": {}}, "page: "),
        ({"transport": {}}, "transport: "),
        ({"page": {"link_invalid": {}}}, "page.link_invalid: "),
        ({"page": {"link_invalid": {"heading": None}}}, "page.link_invalid: "),
        ({"page": {"link_invalid": {}}, "transport": {"busy": "Hold on a moment."}}, "page.link_invalid: "),
    ],
)
async def test_put_outside_the_words_model_answers_422_naming_the_declared_path(
    web_env, stub_app, fake_redis: FakeRedis, body, refusal: str
):
    resp = await route_at(stub_app, _WORDS, "PUT").handler(_request("PUT", json_body=body))
    assert resp.status_code == 422
    assert _body(resp)["error"].startswith(f"invalid request body: {refusal}")
    assert await get_words(IDENTITY) is None


@pytest.mark.parametrize("method", ["GET", "PUT", "DELETE"])
async def test_words_doors_answer_the_store_off_refusal(no_web_env, stub_app, method: str):
    resp = await route_at(stub_app, _WORDS, method).handler(
        _request(method, json_body=_BODY if method == "PUT" else None)
    )
    assert resp.status_code == 501
    assert _body(resp) == {
        "error": "web channel transcript store is not configured",
        "code": "web_transcript_store_off",
    }


@pytest.mark.parametrize("method", ["GET", "PUT", "DELETE"])
async def test_words_doors_refuse_an_unusable_identity(web_env, stub_app, fake_redis: FakeRedis, method: str):
    resp = await route_at(stub_app, _WORDS, method).handler(
        _request(method, identity="site:alpha", json_body=_BODY if method == "PUT" else None)
    )
    assert resp.status_code == 422
