"""Interactions human answer door and the answer-door audience-isolation matrix."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from tai42_contract.interactions import AnswerFormat, InteractionRequest

from tai42_skeleton.interactions.store import InteractionStore
from tai42_skeleton.routers import interactions as router

from ..._http_responses import response_error
from ._harness import _identity, _plain_request, _seed, _seed_addressed, make_request


async def test_answer_unknown_interaction_404(wired):
    req = make_request("POST", path_params={"interaction_id": "ghost"}, body=b'{"answer":"hi"}')
    resp = await router.answer(req)
    assert resp.status_code == 404


async def test_answer_external_rejected_400(wired):
    await _seed(wired)
    req = make_request("POST", path_params={"interaction_id": "i1"}, body=b'{"answer":"x"}')
    resp = await router.answer(req)
    assert resp.status_code == 400
    assert "callback URL" in response_error(resp)


async def test_answer_text_then_second_is_409(wired):
    now = datetime.now(UTC)
    req_model = InteractionRequest(
        interaction_id="t1",
        group_id="g",
        question="?",
        answer_format=AnswerFormat.TEXT,
        reply_to=wired.store.reply_key("t1"),
        created_at=now,
        timeout_at=now + timedelta(seconds=60),
    )
    await wired.store.add(wired.fake, req_model, idle_ttl=86400)

    first = await router.answer(make_request("POST", path_params={"interaction_id": "t1"}, body=b'{"answer":"hello"}'))
    assert first.status_code == 200
    second = await router.answer(make_request("POST", path_params={"interaction_id": "t1"}, body=b'{"answer":"again"}'))
    assert second.status_code == 409


async def test_answer_oversized_body_413(wired):
    wired.settings.callback_max_body_bytes = 10
    req = make_request("POST", path_params={"interaction_id": "ghost"}, body=b"x" * 100)
    resp = await router.answer(req)
    assert resp.status_code == 413


async def test_answer_invalid_value_400(wired):
    now = datetime.now(UTC)
    req_model = InteractionRequest(
        interaction_id="c1",
        group_id="g",
        question="?",
        answer_format=AnswerFormat.CONFIRM,
        reply_to=wired.store.reply_key("c1"),
        created_at=now,
        timeout_at=now + timedelta(seconds=60),
    )
    await wired.store.add(wired.fake, req_model, idle_ttl=86400)
    req = make_request("POST", path_params={"interaction_id": "c1"}, body=b'{"answer":"not-a-bool"}')
    resp = await router.answer(req)
    assert resp.status_code == 400


async def test_answer_text_non_string_400(wired):
    await wired.store.add(wired.fake, _plain_request(wired.store, AnswerFormat.TEXT), idle_ttl=86400)
    resp = await router.answer(make_request("POST", path_params={"interaction_id": "p1"}, body=b'{"answer":123}'))
    assert resp.status_code == 400


async def test_answer_select_valid_and_invalid(wired):
    req = _plain_request(wired.store, AnswerFormat.SELECT, payload={"options": ["a", "b"]})
    await wired.store.add(wired.fake, req, idle_ttl=86400)
    bad = await router.answer(make_request("POST", path_params={"interaction_id": "p1"}, body=b'{"answer":"c"}'))
    assert bad.status_code == 400
    good = await router.answer(make_request("POST", path_params={"interaction_id": "p1"}, body=b'{"answer":"a"}'))
    assert good.status_code == 200


async def test_answer_form_branches(wired):
    schema = {"type": "object", "required": ["x"], "properties": {"x": {"type": "integer"}}}
    req = _plain_request(wired.store, AnswerFormat.FORM, payload={"schema": schema})
    await wired.store.add(wired.fake, req, idle_ttl=86400)
    non_dict = await router.answer(make_request("POST", path_params={"interaction_id": "p1"}, body=b'{"answer":"str"}'))
    assert non_dict.status_code == 400
    bad = await router.answer(make_request("POST", path_params={"interaction_id": "p1"}, body=b'{"answer":{"y":1}}'))
    assert bad.status_code == 400
    ok = await router.answer(make_request("POST", path_params={"interaction_id": "p1"}, body=b'{"answer":{"x":1}}'))
    assert ok.status_code == 200


async def test_answer_confirm_valid(wired):
    await wired.store.add(wired.fake, _plain_request(wired.store, AnswerFormat.CONFIRM), idle_ttl=86400)
    resp = await router.answer(make_request("POST", path_params={"interaction_id": "p1"}, body=b'{"answer":true}'))
    assert resp.status_code == 200


async def test_answer_form_malformed_stored_schema_400(wired):
    # A stored form question whose schema is truthy-but-not-a-dict is rejected
    # loudly rather than waving the answer through.
    req = _plain_request(wired.store, AnswerFormat.FORM, payload={"schema": "not-a-dict"})
    await wired.store.add(wired.fake, req, idle_ttl=86400)
    resp = await router.answer(make_request("POST", path_params={"interaction_id": "p1"}, body=b'{"answer":{"x":1}}'))
    assert resp.status_code == 400


async def test_answer_lost_race_is_409(wired, monkeypatch):
    await wired.store.add(wired.fake, _plain_request(wired.store, AnswerFormat.TEXT), idle_ttl=86400)

    async def _lose(*args, **kwargs):
        return False

    monkeypatch.setattr(InteractionStore, "record_answer", _lose)
    resp = await router.answer(make_request("POST", path_params={"interaction_id": "p1"}, body=b'{"answer":"hi"}'))
    assert resp.status_code == 409


_UNDESCRIBED = {"type": "object"}
_EVERY_LEVEL_DESCRIBED = {"type": "object", "additionalProperties": {"$ref": "#"}}


@pytest.mark.parametrize(
    ("schema", "levels", "why"),
    [
        (_UNDESCRIBED, 230, "the answer of interaction 'p1' cannot be stored and read back: "),
        (_UNDESCRIBED, 3000, "the answer of interaction 'p1' cannot be stored and read back: "),
        (_EVERY_LEVEL_DESCRIBED, 3000, "answer nests too deeply to check"),
    ],
)
async def test_an_answer_nested_too_deep_is_refused_400_naming_why_and_nothing_is_recorded(wired, schema, levels, why):
    req = _plain_request(wired.store, AnswerFormat.FORM, payload={"schema": schema})
    await wired.store.add(wired.fake, req, idle_ttl=86400)
    body = b'{"answer":' + b'{"a":' * levels + b"1" + b"}" * levels + b"}"
    resp = await router.answer(make_request("POST", path_params={"interaction_id": "p1"}, body=body))
    assert resp.status_code == 400
    assert response_error(resp).startswith(why)
    state = await wired.store.get_state(wired.fake, "p1")
    assert state is not None
    assert (state.status, state.response) == ("pending", None)


@pytest.mark.parametrize(("number", "shown"), [("NaN", "nan"), ("Infinity", "inf"), ("-Infinity", "-inf")])
async def test_an_answer_holding_a_non_finite_number_is_refused_400_naming_why_and_nothing_is_recorded(
    wired, number, shown
):
    # The body parses (Python's JSON reader takes these tokens), but JSON cannot carry the number:
    # the answer is refused rather than recorded as null, and the ask stays pending.
    req = _plain_request(wired.store, AnswerFormat.FORM, payload={"schema": {"type": "object"}})
    await wired.store.add(wired.fake, req, idle_ttl=86400)
    body = b'{"answer":{"x":[1.5,' + number.encode() + b"]}}"
    resp = await router.answer(make_request("POST", path_params={"interaction_id": "p1"}, body=body))
    assert resp.status_code == 400
    assert response_error(resp) == f"the answer of interaction 'p1' holds a number JSON cannot carry ({shown})"
    state = await wired.store.get_state(wired.fake, "p1")
    assert state is not None
    assert (state.status, state.response) == ("pending", None)


async def test_answer_invalid_json_body_400(wired):
    resp = await router.answer(make_request("POST", path_params={"interaction_id": "p1"}, body=b"not json"))
    assert resp.status_code == 400
    assert response_error(resp) == "invalid JSON body"


async def test_answer_missing_answer_key_400(wired):
    resp = await router.answer(make_request("POST", path_params={"interaction_id": "p1"}, body=b"{}"))
    assert resp.status_code == 400


def _answer(iid: str):
    return router.answer(make_request("POST", path_params={"interaction_id": iid}, body=b'{"answer":"x"}'))


async def test_the_key_of_an_ask_answers_it_200(wired):
    await _seed_addressed(wired, "ad", "gad", "alice", key="keyA")
    with _identity(user_id="keyA", owner="alice"):
        resp = await _answer("ad")
    assert resp.status_code == 200


async def test_a_sibling_key_answers_an_ask_of_another_key_403(wired):
    # The ask's key is keyA; a DIFFERENT key keyB of the same owner is denied.
    await _seed_addressed(wired, "ad", "gad", "alice", key="keyA")
    with _identity(user_id="keyB", owner="alice"):
        resp = await _answer("ad")
    assert resp.status_code == 403
    assert response_error(resp) == "interaction is addressed to another identity"


async def test_the_addressed_account_answers_its_ask_and_is_recorded_as_the_answerer_200(wired):
    await _seed_addressed(wired, "ad", "gad", "alice", key="keyA")
    with _identity(user_id="alice"):
        resp = await _answer("ad")
    assert resp.status_code == 200
    state = await wired.store.get_state(wired.fake, "ad")
    assert state is not None
    assert state.response is not None
    assert state.response.answered_by == "alice"


@pytest.mark.parametrize(
    ("user_id", "is_admin"), [("bob", False), ("root", True)], ids=["a-member", "an-administrator"]
)
async def test_another_caller_answers_an_addressed_ask_403(wired, user_id, is_admin):
    await _seed_addressed(wired, "ad", "gad", "alice")
    with _identity(user_id=user_id, is_admin=is_admin):
        resp = await _answer("ad")
    assert resp.status_code == 403
    assert response_error(resp) == "interaction is addressed to another identity"


async def test_an_administrator_answers_an_unaddressed_ask_200(wired):
    await _seed_addressed(wired, "un", "gun", None)
    with _identity(user_id="op1", is_admin=True):
        resp = await _answer("un")
    assert resp.status_code == 200


@pytest.mark.parametrize(
    ("user_id", "owner"), [("alice", None), ("keyA", "alice")], ids=["a-member-s-account", "a-member-s-key"]
)
async def test_a_member_answers_an_unaddressed_ask_403(wired, user_id, owner):
    await _seed_addressed(wired, "un", "gun", None)
    with _identity(user_id=user_id, owner=owner):
        resp = await _answer("un")
    assert resp.status_code == 403
    assert response_error(resp) == "interaction is addressed to the administrators"
