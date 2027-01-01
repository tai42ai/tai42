"""The answer door — the claim-and-append happy path, link-param enrichment, the
transport bounds on the claimed value, the policy of each claim outcome, the restore that
meets an end landed during the claim, the re-answer cap, and the write-order gate on
the answered frame."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from starlette.requests import Request
from tai42_contract.channels import AnswerClaim, AnswerClaimOutcome, ChannelSettlement
from tai42_contract.conversations import INBOUND_FORM_MAX_BYTES
from tai42_kit.interactions import CallbackUrlRefusedError
from tai42_kit.settings import reset_all_settings

import tai42_channel_web.routes  # noqa: F401  (route registration side-effect)
from tai42_channel_web.channel import WebChannel
from tai42_channel_web.routes.answer_routes import AnswerClaimError
from tai42_channel_web.routes.callback_pin import CallbackPrefixUnsetError
from tai42_channel_web.store.questions import QuestionRecord, claim_question, reserve_question
from tai42_channel_web.store.transcript import transcript_order

from .conftest import (
    _ANSWER,
    _FOREIGN_ORIGIN,
    CALLBACK,
    EXTERNAL_PAGES,
    IDENTITY,
    QUESTION_GONE,
    SESSION_TOKEN,
    TRANSCRIPT_KEY,
    VISITOR_ID,
    FakeRedis,
    _answer_request,
    _body,
    _handler,
    _seed_question,
    _set_own,
    _settings_reads,
    make_delivery,
    register,
)

pytestmark = pytest.mark.usefixtures("web_env")


async def test_an_answer_is_claimed_in_process_and_appends_answered(web_env, stub_app, registered_session: FakeRedis):
    await _seed_question()

    resp = await _handler(stub_app, _ANSWER)(_answer_request(answer="staging"))

    assert resp.status_code == 200
    assert _body(resp) == {"data": {"status": "answered"}}
    answered = json.loads(registered_session.streams[TRANSCRIPT_KEY][0][1]["data"])
    assert stub_app.channels.claim_calls == [
        SimpleNamespace(
            callback_url=CALLBACK, answer="staging", medium_message_id=answered["id"], params=None, locale=None
        )
    ]
    assert answered["interaction_id"] == "int-1"
    assert answered["answer"] == "staging"


async def test_an_answer_is_claimed_with_the_session_link_params(web_env, stub_app, fake_redis: FakeRedis):
    # A session created with link params (a ``GET /chat?ref=spring&n=3`` captured on the
    # registration) answers a pending ask: the claim carries those params beside the answer, the
    # same enrichment a MESSAGE turn from this session delivers, so a tool reading
    # ``InteractionResponse.params`` sees them on an answer too.
    register(fake_redis, SESSION_TOKEN, VISITOR_ID, IDENTITY, {"ref": "spring", "n": "3"})
    await _seed_question()

    resp = await _handler(stub_app, _ANSWER)(_answer_request(answer="staging"))

    assert resp.status_code == 200
    (claimed,) = stub_app.channels.claim_calls
    assert claimed.params == {"ref": "spring", "n": "3"}


async def test_an_answer_is_claimed_with_the_browser_s_language(web_env, stub_app, registered_session: FakeRedis):
    await _seed_question()
    accept = [(b"accept-language", b"fr-ca,fr;q=0.9")]

    await _handler(stub_app, _ANSWER)(_answer_request(answer="staging", extra_headers=accept))

    assert [claimed.locale for claimed in stub_app.channels.claim_calls] == ["fr-CA"]


async def test_answer_with_over_limit_session_params_is_a_422_and_keeps_the_record(
    web_env, stub_app, fake_redis: FakeRedis
):
    # An over-count captured param set is re-bounded here (the same validator the message
    # door applies), so a bad set is a clean 422 rather than an opaque claim error — and
    # the refusal happens BEFORE the claim, so nothing is claimed and the record survives
    # for a corrected retry.
    register(fake_redis, SESSION_TOKEN, VISITOR_ID, IDENTITY, {f"k{i}": "v" for i in range(17)})
    await _seed_question()

    resp = await _handler(stub_app, _ANSWER)(_answer_request(answer="x"))

    assert resp.status_code == 422
    assert stub_app.channels.claim_calls == []
    assert "channel:web:question:int-1" in fake_redis.store


async def test_answer_without_a_session_cookie_is_401(web_env, stub_app, fake_redis: FakeRedis):
    resp = await _handler(stub_app, _ANSWER)(_answer_request(answer="x", token=None))
    assert resp.status_code == 401
    assert _body(resp)["code"] == "session_missing"


async def test_answer_with_an_unregistered_token_is_401(web_env, stub_app, fake_redis: FakeRedis):
    resp = await _handler(stub_app, _ANSWER)(_answer_request(answer="x"))
    assert resp.status_code == 401


async def test_answer_cross_origin_is_403(web_env, stub_app, registered_session: FakeRedis):
    resp = await _handler(stub_app, _ANSWER)(_answer_request(answer="x", extra_headers=_FOREIGN_ORIGIN))
    assert resp.status_code == 403
    assert _body(resp)["code"] == "origin_mismatch"


async def test_answer_unconfigured_store_is_501(no_web_env, stub_app):
    resp = await _handler(stub_app, _ANSWER)(_answer_request(answer="x"))
    assert resp.status_code == 501


async def test_answer_from_another_conversation_is_404_and_keeps_the_record(
    web_env, stub_app, registered_session: FakeRedis
):
    # A question is answerable only from the conversation it was asked in — and the
    # refusal never reveals that it exists, nor consumes it.
    await _seed_question(address="other-visitor-id")
    resp = await _handler(stub_app, _ANSWER)(_answer_request(answer="x"))
    assert resp.status_code == 404
    assert _body(resp) == QUESTION_GONE
    assert "channel:web:question:int-1" in registered_session.store
    assert stub_app.channels.claim_calls == []


@pytest.mark.parametrize("page", EXTERNAL_PAGES)
async def test_an_answer_to_an_external_question_is_404_and_claims_nothing(
    web_env, stub_app, registered_session: FakeRedis, caplog, page
):
    # An external question is completed at its page, never through this door: its record
    # names no callback, so a POST naming it gets the door's one not-found answer and
    # consumes nothing — the record stays for the question's settle.
    await WebChannel().deliver(make_delivery(answer_format="external", callback_url=page))
    with caplog.at_level("ERROR"):
        resp = await _handler(stub_app, _ANSWER)(_answer_request(answer="yes"))
    assert resp.status_code == 404
    assert _body(resp) == QUESTION_GONE
    assert stub_app.channels.claim_calls == []
    assert "channel:web:question:int-1" in registered_session.store
    assert [r for r in caplog.records if r.levelname == "ERROR"] == []


async def test_answer_invalid_json(web_env, stub_app, registered_session: FakeRedis):
    resp = await _handler(stub_app, _ANSWER)(_answer_request(raw_body=b"{bad"))
    assert resp.status_code == 400


async def test_answer_oversized_body_is_413(web_env, stub_app, registered_session: FakeRedis, monkeypatch):
    from tai42_kit.settings import reset_all_settings

    monkeypatch.setenv("CHANNEL_WEB_MAX_BODY_BYTES", "64")
    reset_all_settings()
    resp = await _handler(stub_app, _ANSWER)(_answer_request(answer="x" * 500))
    assert resp.status_code == 413


async def test_answer_missing_answer_key(web_env, stub_app, registered_session: FakeRedis):
    resp = await _handler(stub_app, _ANSWER)(_answer_request(raw_body=json.dumps({"identity": IDENTITY}).encode()))
    assert resp.status_code == 400


@pytest.mark.parametrize("named", [{}, {"identity": "  "}, {"identity": "site:alpha"}, {"identity": 7}])
async def test_an_answer_naming_no_usable_chat_is_422(web_env, stub_app, registered_session: FakeRedis, named: dict):
    # The session is looked up by the chat the body names, so a body that names none is refused first.
    await _seed_question()
    resp = await _handler(stub_app, _ANSWER)(_answer_request(raw_body=json.dumps({"answer": "x", **named}).encode()))
    assert resp.status_code == 422
    assert "identity" in _body(resp)["error"]
    assert stub_app.channels.claim_calls == []


@pytest.mark.parametrize("answer", [["a", "b"], None])
async def test_answer_rejects_a_non_scalar_non_object_value(web_env, stub_app, registered_session: FakeRedis, answer):
    # A web answer is one scalar (text/confirm/select) or a form object; a list or a
    # bare null is neither, and the record is never claimed for a value the door will
    # not take.
    await _seed_question()
    resp = await _handler(stub_app, _ANSWER)(_answer_request(answer=answer))
    assert resp.status_code == 422
    assert stub_app.channels.claim_calls == []
    assert "channel:web:question:int-1" in registered_session.store


async def test_an_answer_that_is_a_form_object_is_claimed_as_it_is(web_env, stub_app, registered_session: FakeRedis):
    # A form answer is a JSON object; it is claimed as-is and persisted into the
    # chat.answered frame. The claim validates it against the stored schema —
    # this door only bounds its shape and size.
    await _seed_question()
    answer = {"name": "Ada", "count": 3}

    resp = await _handler(stub_app, _ANSWER)(_answer_request(answer=answer))

    assert resp.status_code == 200
    answered = json.loads(registered_session.streams[TRANSCRIPT_KEY][0][1]["data"])
    (claimed,) = stub_app.channels.claim_calls
    assert claimed.answer == answered["answer"] == answer


def _sent_as_utf8(answer: dict) -> Request:
    """The answer as a browser sends it: its letters as UTF-8, not as ``\\u`` escapes."""
    return _answer_request(raw_body=json.dumps({"identity": IDENTITY, "answer": answer}, ensure_ascii=False).encode())


async def test_an_answer_object_is_bounded_by_its_utf8_bytes(web_env, stub_app, registered_session: FakeRedis):
    # A Hebrew letter is two bytes of UTF-8, so an object of the bound's exact size passes and one more
    # letter does not.
    await _seed_question()
    room = INBOUND_FORM_MAX_BYTES - len('{"note":""}')
    fits = {"note": "ש" * (room // 2)}
    over = {"note": "ש" * (room // 2 + 1)}

    refused = await _handler(stub_app, _ANSWER)(_sent_as_utf8(over))
    assert refused.status_code == 422
    assert f"over the {INBOUND_FORM_MAX_BYTES} allowed" in _body(refused)["error"]
    assert stub_app.channels.claim_calls == []

    assert (await _handler(stub_app, _ANSWER)(_sent_as_utf8(fits))).status_code == 200
    assert stub_app.channels.claim_calls[0].answer == fits


async def test_answer_rejects_an_oversized_object(web_env, stub_app, registered_session: FakeRedis):
    # An object whose serialized size exceeds the object cap is a precise 422 (it fits
    # under the body cap), never claimed, and the record is kept.
    await _seed_question()
    answer = {"blob": "x" * (33 * 1024)}
    resp = await _handler(stub_app, _ANSWER)(_answer_request(answer=answer))
    assert resp.status_code == 422
    assert f"over the {INBOUND_FORM_MAX_BYTES} allowed" in _body(resp)["error"]
    assert stub_app.channels.claim_calls == []
    assert "channel:web:question:int-1" in registered_session.store


async def test_answer_rejects_a_non_finite_number_inside_an_object(web_env, stub_app, registered_session: FakeRedis):
    # ``json.loads`` accepts ``Infinity`` nested in an object; taking it would persist a
    # bad token into the transcript.
    await _seed_question()
    resp = await _handler(stub_app, _ANSWER)(
        _answer_request(raw_body=b'{"identity": "site-alpha", "answer": {"x": Infinity}}')
    )
    assert resp.status_code == 422
    assert _body(resp)["error"] == "answer numbers must be finite (NaN and Infinity are not JSON)"
    assert stub_app.channels.claim_calls == []
    assert TRANSCRIPT_KEY not in registered_session.streams
    assert "channel:web:question:int-1" in registered_session.store


@pytest.mark.parametrize("number", ["1e999", "Infinity", "NaN"])
async def test_answer_rejects_a_non_finite_number(web_env, stub_app, registered_session: FakeRedis, number: str):
    # ``json.loads`` accepts these; taking one persists an ``Infinity`` token into the
    # transcript, which then fails the page's own JSON parse on every reconnect for the
    # whole transcript TTL.
    await _seed_question()
    resp = await _handler(stub_app, _ANSWER)(
        _answer_request(raw_body=f'{{"identity": "{IDENTITY}", "answer": {number}}}'.encode())
    )

    assert resp.status_code == 422
    assert _body(resp)["error"] == "answer must be a finite number"
    assert stub_app.channels.claim_calls == []
    assert TRANSCRIPT_KEY not in registered_session.streams
    assert "channel:web:question:int-1" in registered_session.store


async def test_answer_rejects_an_over_long_string(web_env, stub_app, registered_session: FakeRedis):
    resp = await _handler(stub_app, _ANSWER)(_answer_request(answer="x" * 8001))
    assert resp.status_code == 422
    assert "8000 characters" in _body(resp)["error"]


@pytest.mark.parametrize("answer", ["staging", True, 3, 1.5])
async def test_every_scalar_answer_is_claimed_as_it_is(web_env, stub_app, registered_session: FakeRedis, answer):
    await _seed_question()
    resp = await _handler(stub_app, _ANSWER)(_answer_request(answer=answer))
    assert resp.status_code == 200
    (claimed,) = stub_app.channels.claim_calls
    assert claimed.answer == answer


async def test_answer_unknown_question_404(web_env, stub_app, registered_session: FakeRedis):
    resp = await _handler(stub_app, _ANSWER)(_answer_request(answer="x"))
    assert resp.status_code == 404
    assert _body(resp) == QUESTION_GONE


async def test_answer_claim_lost_to_a_duplicate_is_404(
    web_env, stub_app, registered_session: FakeRedis, monkeypatch: pytest.MonkeyPatch
):
    # The ownership peek passed, then a concurrent duplicate POST claimed the record
    # first: the loser answers 404 rather than claiming the answer without its record.
    await _seed_question()

    async def _claimed_elsewhere(key: str) -> None:
        return None

    monkeypatch.setattr(registered_session, "getdel", _claimed_elsewhere)
    resp = await _handler(stub_app, _ANSWER)(_answer_request(answer="x"))
    assert resp.status_code == 404
    assert _body(resp) == QUESTION_GONE
    assert stub_app.channels.claim_calls == []


async def test_answer_claim_lost_to_the_questions_settle_is_the_uniform_404(
    web_env, stub_app, registered_session: FakeRedis, monkeypatch: pytest.MonkeyPatch
):
    # The ownership peek passed, then the platform's settle claimed the record before this
    # door's GETDEL: the card is settled by the settle's frame, and the door says only that
    # the question is gone.
    record = await _seed_question()
    getdel = registered_session.getdel

    async def _settled_first(key: str) -> object:
        await WebChannel().settle(_settlement(record, "answered"))
        return await getdel(key)

    monkeypatch.setattr(registered_session, "getdel", _settled_first)
    resp = await _handler(stub_app, _ANSWER)(_answer_request(answer="x"))

    assert resp.status_code == 404
    assert _body(resp) == QUESTION_GONE
    assert stub_app.channels.claim_calls == []
    (frame,) = _settled_frames(registered_session)
    assert frame["end"] == "answered"


def _settled_frames(fake: FakeRedis) -> list[dict]:
    return [
        json.loads(fields["data"])
        for _, fields in fake.streams.get(TRANSCRIPT_KEY, [])
        if fields["event"] == "chat.settled"
    ]


def _frame_events(fake: FakeRedis) -> list[str]:
    return [fields["event"] for _, fields in fake.streams.get(TRANSCRIPT_KEY, [])]


async def test_a_claim_another_answer_beat_settles_the_card_answered(web_env, stub_app, registered_session: FakeRedis):
    # The recorded answer is someone else's, so no chat.answered frame is written — it would show
    # the visitor a value that was never recorded — and the card settles answered; the record stays
    # dropped.
    await _seed_question()
    stub_app.channels.claim_result = AnswerClaim(AnswerClaimOutcome.ALREADY_ANSWERED)

    resp = await _handler(stub_app, _ANSWER)(_answer_request(answer="mine"))

    assert resp.status_code == 409
    assert _body(resp) == {"error": "that question was already answered", "code": "already_answered"}
    assert _frame_events(registered_session) == ["chat.settled"]
    (frame,) = _settled_frames(registered_session)
    assert {key: frame[key] for key in ("interaction_id", "end")} == {"interaction_id": "int-1", "end": "answered"}
    assert "channel:web:question:int-1" not in registered_session.store


@pytest.mark.parametrize(
    "outcome", [AnswerClaimOutcome.WITHDRAWN, AnswerClaimOutcome.CLOSED, AnswerClaimOutcome.CALLER_ASK]
)
async def test_a_question_that_takes_no_answer_settles_the_card_withdrawn_and_restores_nothing(
    web_env, stub_app, registered_session: FakeRedis, caplog: pytest.LogCaptureFixture, outcome: AnswerClaimOutcome
):
    await _seed_question()
    stub_app.channels.claim_result = AnswerClaim(outcome, reason="ask int-1 takes no answer (operator detail)")

    with caplog.at_level("INFO"):
        resp = await _handler(stub_app, _ANSWER)(_answer_request(answer="x"))

    assert resp.status_code == 409
    # The claim's own text is the operator's: it goes to the log, never to the anonymous visitor.
    assert _body(resp) == {"error": "that question was closed", "code": "question_closed"}
    assert any("operator detail" in r.getMessage() for r in caplog.records)
    (frame,) = _settled_frames(registered_session)
    assert {key: frame[key] for key in ("interaction_id", "end")} == {"interaction_id": "int-1", "end": "withdrawn"}
    assert "channel:web:question:int-1" not in registered_session.store


async def test_a_question_gone_before_the_deadline_settles_the_card_withdrawn_and_answers_closed(
    web_env, stub_app, registered_session: FakeRedis
):
    await _seed_question()
    stub_app.channels.claim_result = AnswerClaim(AnswerClaimOutcome.GONE)

    resp = await _handler(stub_app, _ANSWER)(_answer_request(answer="x"))

    assert resp.status_code == 409
    assert _body(resp) == {"error": "that question was closed", "code": "question_closed"}
    (frame,) = _settled_frames(registered_session)
    assert frame["end"] == "withdrawn"
    assert "channel:web:question:int-1" not in registered_session.store


async def test_a_refused_answer_is_put_back_and_hands_on_the_claims_reason(
    web_env, stub_app, registered_session: FakeRedis
):
    await _seed_question()
    stub_app.channels.claim_result = _refused("answer does not match a text question")
    resp = await _handler(stub_app, _ANSWER)(_answer_request(answer="x"))
    assert resp.status_code == 400
    assert _body(resp) == {
        "error": "answer does not match a text question",
        "code": "answer_refused",
        "reason": "answer does not match a text question",
    }
    # Kept so the visitor can re-answer.
    assert "channel:web:question:int-1" in registered_session.store
    assert _frame_events(registered_session) == []


async def test_a_question_refused_past_its_re_answers_is_refused_before_any_claim_and_keeps_its_record(
    web_env, stub_app, registered_session: FakeRedis, monkeypatch
):
    monkeypatch.setenv("CHANNEL_WEB_MAX_ANSWER_RETRIES", "2")
    reset_all_settings()
    record = await _seed_question()
    handler = _handler(stub_app, _ANSWER)
    stub_app.channels.claim_result = _refused("answer does not match a select question")

    for _ in range(3):
        refused = await handler(_answer_request(answer="nope"))
        assert refused.status_code == 400
        assert _body(refused)["code"] == "answer_refused"
        assert "channel:web:question:int-1" in registered_session.store

    spent = await handler(_answer_request(answer="nope"))

    assert spent.status_code == 400
    assert _body(spent) == {
        "error": "that question can no longer be answered",
        "code": "answer_retries_spent",
        "reason": "no_reason_final",
    }
    assert len(stub_app.channels.claim_calls) == 3
    # The record stands, so an end elsewhere still settles the card.
    assert "channel:web:question:int-1" in registered_session.store
    await WebChannel().settle(_settlement(record, "answered"))
    (frame,) = _settled_frames(registered_session)
    assert frame["end"] == "answered"
    assert "channel:web:question:int-1" not in registered_session.store


def _refused(reason: str) -> AnswerClaim:
    return AnswerClaim(AnswerClaimOutcome.REFUSED, reason=reason)


def _settlement(record: QuestionRecord, end: str) -> ChannelSettlement:
    return ChannelSettlement(
        interaction_id="int-1",
        recipient=f"{IDENTITY}:{VISITOR_ID}",
        timeout_at=record.timeout_at,
        end=end,  # type: ignore[arg-type]
    )


def _during_the_claim(monkeypatch: pytest.MonkeyPatch, stub_app: Any, happens: Callable[[], Awaitable[object]]) -> None:
    """``happens`` runs while the claim is in flight, before it ends as the test set it."""
    claim_answer = stub_app.channels.claim_answer

    async def _claim(callback_url: str, answer: Any, **kwargs: Any) -> AnswerClaim:
        await happens()
        return await claim_answer(callback_url, answer, **kwargs)

    monkeypatch.setattr(stub_app.channels, "claim_answer", _claim)


async def _past_the_deadline(record: QuestionRecord) -> None:
    await asyncio.sleep((record.timeout_at - datetime.now(UTC)).total_seconds() + 0.05)


_LOST_CLAIM_REPLIES = [
    ("answered", {"error": "that question was already answered", "code": "already_answered"}),
    ("withdrawn", {"error": "that question was closed", "code": "question_closed"}),
]

# A claim that did not land, and the line of it the door logs where its reply does not carry it.
_LOST_CLAIMS = pytest.mark.parametrize(
    ("failure", "logged"),
    [
        (_refused("pick a date"), "pick a date"),
        (AnswerClaim(AnswerClaimOutcome.HANDLER_FAILED, reason="the check raised"), "the check raised"),
        (ConnectionError("the store is away"), "the store is away"),
    ],
    ids=["refused", "handler-failed", "raised"],
)


def _claim_ends(stub_app: Any, failure: AnswerClaim | Exception) -> None:
    if isinstance(failure, Exception):
        stub_app.channels.claim_error = failure
    else:
        stub_app.channels.claim_result = failure


def _lost_claim_warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelname == "WARNING" and "did not land" in r.getMessage()]


@pytest.mark.parametrize(("end", "body"), _LOST_CLAIM_REPLIES)
@_LOST_CLAIMS
async def test_a_claim_that_failed_while_an_end_landed_settles_the_card_with_that_end_and_logs_the_failure(
    web_env,
    stub_app,
    registered_session: FakeRedis,
    monkeypatch,
    caplog: pytest.LogCaptureFixture,
    failure,
    logged,
    end,
    body,
):
    record = await _seed_question()
    _claim_ends(stub_app, failure)
    # The platform's end lands, and settles the channel, while the claim is in flight.
    _during_the_claim(monkeypatch, stub_app, lambda: WebChannel().settle(_settlement(record, end)))

    with caplog.at_level("WARNING"):
        resp = await _handler(stub_app, _ANSWER)(_answer_request(answer="x"))

    assert resp.status_code == 409
    assert _body(resp) == body
    (frame,) = _settled_frames(registered_session)
    assert {key: frame[key] for key in ("interaction_id", "end")} == {"interaction_id": "int-1", "end": end}
    assert "channel:web:question:int-1" not in registered_session.store
    # The reply names the end; the claim's own failure, which it does not carry, is logged.
    (warning,) = _lost_claim_warnings(caplog)
    assert "int-1" in warning
    assert logged in warning
    assert f"ended during it ({end})" in warning


@_LOST_CLAIMS
async def test_a_claim_that_failed_past_the_deadline_restores_nothing_answers_expired_and_logs_the_failure(
    web_env,
    stub_app,
    registered_session: FakeRedis,
    monkeypatch,
    caplog: pytest.LogCaptureFixture,
    failure,
    logged,
):
    record = await _seed_question(deadline_seconds=0.2)
    _claim_ends(stub_app, failure)
    _during_the_claim(monkeypatch, stub_app, lambda: _past_the_deadline(record))

    with caplog.at_level("WARNING"):
        resp = await _handler(stub_app, _ANSWER)(_answer_request(answer="x"))

    assert resp.status_code == 409
    assert _body(resp) == {"error": "that question expired", "code": "question_expired"}
    assert "channel:web:question:int-1" not in registered_session.store
    # The card lapses on its own clock: no frame.
    assert _settled_frames(registered_session) == []
    (warning,) = _lost_claim_warnings(caplog)
    assert "int-1" in warning
    assert logged in warning
    assert "deadline passed" in warning


@_LOST_CLAIMS
async def test_a_claim_that_failed_and_whose_restore_raised_logs_the_failure_and_answers_the_restore_error(
    web_env,
    stub_app,
    registered_session: FakeRedis,
    monkeypatch,
    caplog: pytest.LogCaptureFixture,
    failure,
    logged,
):
    record = await _seed_question()
    _claim_ends(stub_app, failure)
    # Another record comes to stand under the question's id while the claim is in flight.
    held = replace(record, callback_url="https://app.example/next")
    _during_the_claim(monkeypatch, stub_app, lambda: reserve_question("int-1", held))

    with caplog.at_level("WARNING"), pytest.raises(RuntimeError, match="already held"):
        await _handler(stub_app, _ANSWER)(_answer_request(answer="x"))

    # The restore's error answers the visitor; the claim's own failure, which it does not carry, is logged.
    (warning,) = _lost_claim_warnings(caplog)
    assert "int-1" in warning
    assert logged in warning
    assert "putting its question back failed" in warning
    assert await claim_question("int-1") == held


async def test_a_question_gone_past_the_deadline_answers_expired_and_leaves_the_card_to_its_own_clock(
    web_env, stub_app, registered_session: FakeRedis, monkeypatch
):
    record = await _seed_question(deadline_seconds=0.2)
    stub_app.channels.claim_result = AnswerClaim(AnswerClaimOutcome.GONE)
    _during_the_claim(monkeypatch, stub_app, lambda: _past_the_deadline(record))

    resp = await _handler(stub_app, _ANSWER)(_answer_request(answer="x"))

    assert resp.status_code == 409
    assert _body(resp) == {"error": "that question expired", "code": "question_expired"}
    assert _settled_frames(registered_session) == []
    assert "channel:web:question:int-1" not in registered_session.store


async def test_the_answered_frame_takes_the_write_order_gate(web_env, stub_app, registered_session: FakeRedis):
    # Every agent-side append takes the conversation's gate; this frame must take it too,
    # or the reply an answer sets off could XADD ahead of the frame that
    # settles the question the reply is answering.
    await _seed_question()
    holder = asyncio.Event()

    async def _hold_the_gate() -> None:
        async with transcript_order(IDENTITY, VISITOR_ID):
            holder.set()
            await asyncio.sleep(0)
            await asyncio.sleep(0)

    held = asyncio.create_task(_hold_the_gate())
    await holder.wait()
    answering = asyncio.ensure_future(_handler(stub_app, _ANSWER)(_answer_request(answer="x")))
    await asyncio.sleep(0)
    # The append cannot land while another writer holds the conversation's gate.
    assert TRANSCRIPT_KEY not in registered_session.streams

    await held
    assert (await answering).status_code == 200
    assert TRANSCRIPT_KEY in registered_session.streams


async def test_a_failed_submit_check_restores_and_raises(web_env, stub_app, registered_session: FakeRedis):
    await _seed_question()
    stub_app.channels.claim_result = AnswerClaim(AnswerClaimOutcome.HANDLER_FAILED, reason="the check raised")
    with pytest.raises(AnswerClaimError, match="the check raised"):
        await _handler(stub_app, _ANSWER)(_answer_request(answer="x"))
    assert "channel:web:question:int-1" in registered_session.store


async def test_a_claim_that_raised_restores_and_raises(web_env, stub_app, registered_session: FakeRedis):
    await _seed_question()
    stub_app.channels.claim_error = ConnectionError("the store is away")
    with pytest.raises(ConnectionError, match="the store is away"):
        await _handler(stub_app, _ANSWER)(_answer_request(answer="x"))
    assert "channel:web:question:int-1" in registered_session.store


@pytest.mark.parametrize(
    "stored",
    [
        "https://evil.example/api/interactions/callback/ticket-1",
        "https://app.example/admin",
        "https://app.example/api/interactions/callback/ticket-1?x=1",
    ],
)
async def test_a_stored_callback_outside_the_platform_prefix_is_refused_and_never_claimed(
    web_env, stub_app, registered_session: FakeRedis, caplog, stored
):
    # The record is claimed, pinned and refused: no answer is claimed, the poisoned record is NOT
    # restored, the raise answers 500, and the ERROR log names the host — never the ticket.
    await _seed_question(callback_url=stored)
    with caplog.at_level("ERROR"), pytest.raises(CallbackUrlRefusedError):
        await _handler(stub_app, _ANSWER)(_answer_request(answer="x"))
    assert stub_app.channels.claim_calls == []
    assert "channel:web:question:int-1" not in registered_session.store
    refusal = [r for r in caplog.records if "refused" in r.getMessage()]
    assert refusal
    assert "int-1" in refusal[0].getMessage()
    assert "ticket-1" not in refusal[0].getMessage()


async def test_an_answer_with_no_platform_callback_prefix_is_refused(
    web_env, stub_app, registered_session: FakeRedis, caplog
):
    stub_app.interactions.prefix = None
    await _seed_question()
    with caplog.at_level("ERROR"), pytest.raises(CallbackPrefixUnsetError):
        await _handler(stub_app, _ANSWER)(_answer_request(answer="x"))
    assert stub_app.channels.claim_calls == []
    assert any("public_base_unset" in r.getMessage() for r in caplog.records)


async def test_a_chat_s_own_retries_are_the_ones_counted(web_env, stub_app, registered_session: FakeRedis):
    await _set_own(max_answer_retries=1)
    await _seed_question()
    handler = _handler(stub_app, _ANSWER)
    stub_app.channels.claim_result = _refused("answer does not match a select question")

    codes = [_body(await handler(_answer_request(answer="nope")))["code"] for _ in range(3)]

    assert codes == ["answer_refused", "answer_refused", "answer_retries_spent"]


async def test_an_answer_past_its_retries_is_given_the_conversation_s_reason(
    web_env, stub_app, registered_session: FakeRedis
):
    stub_app.conversations.routes[IDENTITY] = {"no_reason_final": {"fr": "Pas acceptée.", "de": "Nicht angenommen."}}
    await _set_own(max_answer_retries=1)
    await _seed_question()
    handler = _handler(stub_app, _ANSWER)
    stub_app.channels.claim_result = _refused("answer does not match a select question")
    french = [(b"accept-language", b"fr")]
    for _ in range(2):
        await handler(_answer_request(answer="nope", extra_headers=french))

    told = _body(await handler(_answer_request(answer="nope", extra_headers=french)))["reason"]
    stub_app.conversations.languages[VISITOR_ID] = "de"
    stated = _body(await handler(_answer_request(answer="nope", extra_headers=french)))["reason"]

    assert (told, stated) == ("Pas acceptée.", "Nicht angenommen.")


@pytest.mark.parametrize(
    "outcome", [AnswerClaimOutcome.ANSWERED, AnswerClaimOutcome.ALREADY_ANSWERED, AnswerClaimOutcome.WITHDRAWN]
)
async def test_the_frame_of_an_answer_lives_as_long_as_the_chat_s_own_transcript_on_one_settings_read(
    web_env, stub_app, registered_session: FakeRedis, outcome: AnswerClaimOutcome
):
    await _set_own(transcript_ttl_seconds=3600)
    await _seed_question()
    stub_app.channels.claim_result = AnswerClaim(outcome)
    registered_session.events.clear()

    await _handler(stub_app, _ANSWER)(_answer_request(answer="x"))

    assert registered_session.ttls[TRANSCRIPT_KEY] == 3600
    assert len(_settings_reads(registered_session)) == 1
