"""The answer door — the forward-and-append happy path, link-param enrichment, the
transport bounds on the forwarded value, the callback status policy, the restore that
meets an end landed during the forward, the re-answer cap, and the write-order gate on
the answered frame."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime

import httpx
import pytest
from tai42_contract.channels import ChannelSettlement
from tai42_kit.clients.testing import queued_response
from tai42_kit.interactions import CallbackUrlRefusedError
from tai42_kit.settings import reset_all_settings

import tai42_channel_web.routes  # noqa: F401  (route registration side-effect)
from tai42_channel_web.channel import WebChannel
from tai42_channel_web.routes.answer_routes import AnswerForwardError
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
    FakeHttpx,
    FakeRedis,
    _answer_request,
    _body,
    _handler,
    _seed_question,
    make_delivery,
    register,
)

pytestmark = pytest.mark.usefixtures("web_env")


async def test_answer_forwards_and_appends_answered(
    web_env, stub_app, registered_session: FakeRedis, fake_httpx: FakeHttpx
):
    await _seed_question()
    fake_httpx.responses.append(queued_response(200, json={"data": {"status": "answered"}}))

    resp = await _handler(stub_app, _ANSWER)(_answer_request(answer="staging"))

    assert resp.status_code == 200
    assert _body(resp) == {"data": {"status": "answered"}}
    answered = json.loads(registered_session.streams[TRANSCRIPT_KEY][0][1]["data"])
    assert fake_httpx.calls[0] == {
        "url": CALLBACK,
        "json": {"answer": "staging", "medium_message_id": answered["id"]},
        "headers": None,
    }
    assert answered["interaction_id"] == "int-1"
    assert answered["answer"] == "staging"


async def test_answer_forwards_the_session_link_params_beside_the_answer(
    web_env, stub_app, fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    # The reporter's path: a session created with link params (a ``GET /chat?ref=spring&n=3``
    # captured on the registration) answers a pending ask through the ANSWER door. The
    # forwarded body must carry those params BESIDE ``answer`` — the same enrichment a
    # MESSAGE turn from this session delivers — so a tool reading ``InteractionResponse.params``
    # sees them on an answer too, not only on messages.
    register(fake_redis, SESSION_TOKEN, VISITOR_ID, IDENTITY, {"ref": "spring", "n": "3"})
    await _seed_question()
    fake_httpx.responses.append(queued_response(200, json={"data": {"status": "answered"}}))

    resp = await _handler(stub_app, _ANSWER)(_answer_request(answer="staging"))

    assert resp.status_code == 200
    answered = json.loads(fake_redis.streams[TRANSCRIPT_KEY][0][1]["data"])
    assert fake_httpx.calls[0]["json"] == {
        "answer": "staging",
        "medium_message_id": answered["id"],
        "params": {"ref": "spring", "n": "3"},
    }


async def test_answer_with_over_limit_session_params_is_a_422_and_keeps_the_record(
    web_env, stub_app, fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    # An over-count captured param set is re-bounded here (the same validator the message
    # door applies), so a bad set is a clean 422 rather than an opaque callback error — and
    # the refusal happens BEFORE the claim, so nothing is forwarded and the record survives
    # for a corrected retry.
    register(fake_redis, SESSION_TOKEN, VISITOR_ID, IDENTITY, {f"k{i}": "v" for i in range(17)})
    await _seed_question()

    resp = await _handler(stub_app, _ANSWER)(_answer_request(answer="x"))

    assert resp.status_code == 422
    assert fake_httpx.calls == []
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
    web_env, stub_app, registered_session: FakeRedis, fake_httpx: FakeHttpx
):
    # A question is answerable only from the conversation it was asked in — and the
    # refusal never reveals that it exists, nor consumes it.
    await _seed_question(address="other-visitor-id")
    resp = await _handler(stub_app, _ANSWER)(_answer_request(answer="x"))
    assert resp.status_code == 404
    assert _body(resp) == QUESTION_GONE
    assert "channel:web:question:int-1" in registered_session.store
    assert fake_httpx.calls == []


@pytest.mark.parametrize("page", EXTERNAL_PAGES)
async def test_an_answer_to_an_external_question_is_404_and_forwards_nothing(
    web_env, stub_app, registered_session: FakeRedis, fake_httpx: FakeHttpx, caplog, page
):
    # An external question is completed at its page, never through this door: its record
    # names no forward target, so a POST naming it gets the door's one not-found answer and
    # consumes nothing — the record stays for the question's settle.
    await WebChannel().deliver(make_delivery(answer_format="external", callback_url=page))
    with caplog.at_level("ERROR"):
        resp = await _handler(stub_app, _ANSWER)(_answer_request(answer="yes"))
    assert resp.status_code == 404
    assert _body(resp) == QUESTION_GONE
    assert fake_httpx.calls == []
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
    resp = await _handler(stub_app, _ANSWER)(_answer_request(raw_body=json.dumps({"nope": 1}).encode()))
    assert resp.status_code == 400


@pytest.mark.parametrize("answer", [["a", "b"], None])
async def test_answer_rejects_a_non_scalar_non_object_value(
    web_env, stub_app, registered_session: FakeRedis, fake_httpx: FakeHttpx, answer
):
    # A web answer is one scalar (text/confirm/select) or a form object; a list or a
    # bare null is neither, and the record is never claimed for a value the door will
    # not forward.
    await _seed_question()
    resp = await _handler(stub_app, _ANSWER)(_answer_request(answer=answer))
    assert resp.status_code == 422
    assert fake_httpx.calls == []
    assert "channel:web:question:int-1" in registered_session.store


async def test_answer_forwards_a_form_object(web_env, stub_app, registered_session: FakeRedis, fake_httpx: FakeHttpx):
    # A form answer is a JSON object; it is forwarded as-is and persisted into the
    # chat.answered frame. The callback door validates it against the stored schema —
    # this door only bounds its shape and size.
    await _seed_question()
    fake_httpx.responses.append(queued_response(200, json={"data": {"status": "answered"}}))
    answer = {"name": "Ada", "count": 3}

    resp = await _handler(stub_app, _ANSWER)(_answer_request(answer=answer))

    assert resp.status_code == 200
    answered = json.loads(registered_session.streams[TRANSCRIPT_KEY][0][1]["data"])
    assert fake_httpx.calls[0]["json"] == {"answer": answer, "medium_message_id": answered["id"]}
    assert answered["answer"] == answer


async def test_answer_rejects_an_oversized_object(
    web_env, stub_app, registered_session: FakeRedis, fake_httpx: FakeHttpx
):
    # An object whose serialized size exceeds the object cap is a precise 422 (it fits
    # under the body cap), never forwarded, and the record is kept.
    await _seed_question()
    answer = {"blob": "x" * (33 * 1024)}
    resp = await _handler(stub_app, _ANSWER)(_answer_request(answer=answer))
    assert resp.status_code == 422
    assert "serialize to at most" in _body(resp)["error"]
    assert fake_httpx.calls == []
    assert "channel:web:question:int-1" in registered_session.store


async def test_answer_rejects_a_non_finite_number_inside_an_object(
    web_env, stub_app, registered_session: FakeRedis, fake_httpx: FakeHttpx
):
    # ``json.loads`` accepts ``Infinity`` nested in an object; forwarding it would emit
    # invalid JSON to the callback door AND persist a bad token into the transcript.
    await _seed_question()
    resp = await _handler(stub_app, _ANSWER)(_answer_request(raw_body=b'{"answer": {"x": Infinity}}'))
    assert resp.status_code == 422
    assert _body(resp)["error"] == "answer object must contain only finite numbers"
    assert fake_httpx.calls == []
    assert TRANSCRIPT_KEY not in registered_session.streams
    assert "channel:web:question:int-1" in registered_session.store


@pytest.mark.parametrize("raw", [b'{"answer": 1e999}', b'{"answer": Infinity}', b'{"answer": NaN}'])
async def test_answer_rejects_a_non_finite_number(
    web_env, stub_app, registered_session: FakeRedis, fake_httpx: FakeHttpx, raw: bytes
):
    # ``json.loads`` accepts these; forwarding one emits invalid JSON to the callback
    # door AND persists an ``Infinity`` token into the transcript, which then fails the
    # page's own JSON parse on every reconnect for the whole transcript TTL.
    await _seed_question()
    resp = await _handler(stub_app, _ANSWER)(_answer_request(raw_body=raw))

    assert resp.status_code == 422
    assert _body(resp)["error"] == "answer must be a finite number"
    assert fake_httpx.calls == []
    assert TRANSCRIPT_KEY not in registered_session.streams
    assert "channel:web:question:int-1" in registered_session.store


async def test_answer_rejects_an_over_long_string(web_env, stub_app, registered_session: FakeRedis):
    resp = await _handler(stub_app, _ANSWER)(_answer_request(answer="x" * 8001))
    assert resp.status_code == 422
    assert "8000 characters" in _body(resp)["error"]


@pytest.mark.parametrize("answer", ["staging", True, 3, 1.5])
async def test_answer_forwards_every_scalar_shape(
    web_env, stub_app, registered_session: FakeRedis, fake_httpx: FakeHttpx, answer
):
    await _seed_question()
    fake_httpx.responses.append(queued_response(200, json={"data": {"status": "answered"}}))
    resp = await _handler(stub_app, _ANSWER)(_answer_request(answer=answer))
    assert resp.status_code == 200
    answered = json.loads(registered_session.streams[TRANSCRIPT_KEY][0][1]["data"])
    assert fake_httpx.calls[0]["json"] == {"answer": answer, "medium_message_id": answered["id"]}


async def test_answer_unknown_question_404(web_env, stub_app, registered_session: FakeRedis):
    resp = await _handler(stub_app, _ANSWER)(_answer_request(answer="x"))
    assert resp.status_code == 404
    assert _body(resp) == QUESTION_GONE


async def test_answer_claim_lost_to_a_duplicate_is_404(
    web_env, stub_app, registered_session: FakeRedis, fake_httpx: FakeHttpx, monkeypatch: pytest.MonkeyPatch
):
    # The ownership peek passed, then a concurrent duplicate POST claimed the record
    # first: the loser answers 404 rather than forwarding a claimless answer.
    await _seed_question()

    async def _claimed_elsewhere(key: str) -> None:
        return None

    monkeypatch.setattr(registered_session, "getdel", _claimed_elsewhere)
    resp = await _handler(stub_app, _ANSWER)(_answer_request(answer="x"))
    assert resp.status_code == 404
    assert _body(resp) == QUESTION_GONE
    assert fake_httpx.calls == []


async def test_answer_claim_lost_to_the_questions_settle_is_the_uniform_404(
    web_env, stub_app, registered_session: FakeRedis, fake_httpx: FakeHttpx, monkeypatch: pytest.MonkeyPatch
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
    assert fake_httpx.calls == []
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


async def test_a_forward_another_answer_beat_settles_the_card_answered(
    web_env, stub_app, registered_session: FakeRedis, fake_httpx: FakeHttpx
):
    # The callback door's lost-claim reply is an idempotent 200. The recorded answer is someone
    # else's, so no chat.answered frame is written — it would show the visitor a value that was
    # never recorded — and the card settles answered; the record stays dropped.
    await _seed_question()
    fake_httpx.responses.append(queued_response(200, json={"data": {"status": "already_answered"}}))

    resp = await _handler(stub_app, _ANSWER)(_answer_request(answer="mine"))

    assert resp.status_code == 409
    assert _body(resp) == {"error": "that question was already answered", "code": "already_answered"}
    assert _frame_events(registered_session) == ["chat.settled"]
    (frame,) = _settled_frames(registered_session)
    assert {key: frame[key] for key in ("interaction_id", "end")} == {"interaction_id": "int-1", "end": "answered"}
    assert "channel:web:question:int-1" not in registered_session.store


async def test_a_forward_refused_as_withdrawn_settles_the_card_withdrawn_and_restores_nothing(
    web_env, stub_app, registered_session: FakeRedis, fake_httpx: FakeHttpx, caplog: pytest.LogCaptureFixture
):
    await _seed_question()
    fake_httpx.responses.append(queued_response(409, json={"error": "ask int-1 was withdrawn (cancelled)"}))

    with caplog.at_level("INFO"):
        resp = await _handler(stub_app, _ANSWER)(_answer_request(answer="x"))

    assert resp.status_code == 409
    # The door's own text is the operator's: it goes to the log, never to the anonymous visitor.
    assert _body(resp) == {"error": "that question was closed", "code": "question_closed"}
    assert any("was withdrawn (cancelled)" in r.getMessage() for r in caplog.records)
    (frame,) = _settled_frames(registered_session)
    assert {key: frame[key] for key in ("interaction_id", "end")} == {"interaction_id": "int-1", "end": "withdrawn"}
    assert "channel:web:question:int-1" not in registered_session.store


async def test_answer_door_404_before_the_deadline_settles_the_card_withdrawn_and_answers_closed(
    web_env, stub_app, registered_session: FakeRedis, fake_httpx: FakeHttpx
):
    await _seed_question()
    fake_httpx.responses.append(queued_response(404, json={"error": "gone"}))

    resp = await _handler(stub_app, _ANSWER)(_answer_request(answer="x"))

    assert resp.status_code == 409
    assert _body(resp) == {"error": "that question was closed", "code": "question_closed"}
    (frame,) = _settled_frames(registered_session)
    assert frame["end"] == "withdrawn"
    assert "channel:web:question:int-1" not in registered_session.store


async def test_answer_door_400_restores_and_surfaces_error(
    web_env, stub_app, registered_session: FakeRedis, fake_httpx: FakeHttpx
):
    await _seed_question()
    fake_httpx.responses.append(queued_response(400, json={"error": "answer does not match a text question"}))
    resp = await _handler(stub_app, _ANSWER)(_answer_request(answer="x"))
    assert resp.status_code == 400
    assert _body(resp)["error"] == "answer does not match a text question"
    # Kept so the visitor can re-answer.
    assert "channel:web:question:int-1" in registered_session.store


async def test_answer_door_400_non_json_body_is_never_relayed_to_the_visitor(
    web_env, stub_app, registered_session: FakeRedis, fake_httpx: FakeHttpx, caplog: pytest.LogCaptureFixture
):
    # A non-JSON body did not come from the door: it is a proxy or WAF page that
    # answered instead, and it names hosts and software an anonymous visitor is not
    # entitled to. The operator gets it in the log; the visitor gets this door's own
    # refusal.
    await _seed_question()
    fake_httpx.responses.append(queued_response(400, text="<h1>BigProxy 4.2 blocked internal-app-07.corp</h1>"))
    with caplog.at_level("WARNING"):
        resp = await _handler(stub_app, _ANSWER)(_answer_request(answer="x"))

    assert resp.status_code == 400
    assert _body(resp) == {"error": "the answer was refused", "code": "answer_refused"}
    assert "internal-app-07" not in json.dumps(_body(resp))
    assert any("internal-app-07" in r.getMessage() for r in caplog.records)


async def test_answer_door_400_json_without_the_error_envelope_is_never_relayed(
    web_env, stub_app, registered_session: FakeRedis, fake_httpx: FakeHttpx
):
    await _seed_question()
    fake_httpx.responses.append(queued_response(400, json={"detail": "no error key"}))
    resp = await _handler(stub_app, _ANSWER)(_answer_request(answer="x"))
    assert resp.status_code == 400
    assert _body(resp) == {"error": "the answer was refused", "code": "answer_refused"}


async def test_a_question_refused_past_its_re_answers_is_refused_before_any_forward_and_keeps_its_record(
    web_env, stub_app, registered_session: FakeRedis, fake_httpx: FakeHttpx, monkeypatch
):
    # A visitor looping an out-of-enum answer would otherwise forward for as long as
    # the question lives, draining that shared callback bucket for every channel.
    monkeypatch.setenv("CHANNEL_WEB_MAX_ANSWER_RETRIES", "2")
    reset_all_settings()
    record = await _seed_question()
    handler = _handler(stub_app, _ANSWER)
    for _ in range(3):
        fake_httpx.responses.append(queued_response(400, json={"error": "answer does not match a select question"}))

    for _ in range(3):
        refused = await handler(_answer_request(answer="nope"))
        assert refused.status_code == 400
        assert _body(refused) == {
            "error": "answer does not match a select question",
            "code": "answer_refused",
            "reason": "answer does not match a select question",
        }
        assert "channel:web:question:int-1" in registered_session.store

    spent = await handler(_answer_request(answer="nope"))

    assert spent.status_code == 400
    assert _body(spent) == {"error": "that question can no longer be answered", "code": "answer_retries_spent"}
    assert len(fake_httpx.calls) == 3
    # The record stands, so an end elsewhere still settles the card.
    assert "channel:web:question:int-1" in registered_session.store
    await WebChannel().settle(_settlement(record, "answered"))
    (frame,) = _settled_frames(registered_session)
    assert frame["end"] == "answered"
    assert "channel:web:question:int-1" not in registered_session.store


def _settlement(record: QuestionRecord, end: str) -> ChannelSettlement:
    return ChannelSettlement(
        interaction_id="int-1",
        recipient=f"{IDENTITY}:{VISITOR_ID}",
        timeout_at=record.timeout_at,
        end=end,  # type: ignore[arg-type]
    )


def _ended_during_the_forward(
    monkeypatch: pytest.MonkeyPatch, fake_httpx: FakeHttpx, record: QuestionRecord, end: str
) -> None:
    """The platform's end lands, and settles the channel, while the forward is in flight."""
    post = fake_httpx.post

    async def _post(url: str, **kwargs: object) -> httpx.Response:
        await WebChannel().settle(_settlement(record, end))
        return await post(url, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(fake_httpx, "post", _post)


def _deadline_passed_during_the_forward(
    monkeypatch: pytest.MonkeyPatch, fake_httpx: FakeHttpx, record: QuestionRecord
) -> None:
    """The question's deadline passes while the forward is in flight."""
    post = fake_httpx.post

    async def _post(url: str, **kwargs: object) -> httpx.Response:
        await asyncio.sleep((record.timeout_at - datetime.now(UTC)).total_seconds() + 0.05)
        return await post(url, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(fake_httpx, "post", _post)


def _held_again_during_the_forward(
    monkeypatch: pytest.MonkeyPatch, fake_httpx: FakeHttpx, record: QuestionRecord
) -> QuestionRecord:
    """Another record comes to stand under the question's id while the forward is in flight: the restore raises."""
    post = fake_httpx.post
    held = replace(record, callback_url="https://app.example/next")

    async def _post(url: str, **kwargs: object) -> httpx.Response:
        await reserve_question("int-1", held)
        return await post(url, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(fake_httpx, "post", _post)
    return held


_LOST_FORWARD_REPLIES = [
    ("answered", {"error": "that question was already answered", "code": "already_answered"}),
    ("withdrawn", {"error": "that question was closed", "code": "question_closed"}),
]

# A forward that did not land, and the line of it the door logs where its reply does not carry it.
_LOST_FORWARDS = pytest.mark.parametrize(
    ("failure", "logged"),
    [
        (queued_response(400, json={"error": "pick a date"}), "pick a date"),
        (queued_response(500, text="upstream boom"), "HTTP 500: upstream boom"),
        (httpx.ConnectError("no route to host"), "ConnectError"),
    ],
    ids=["refused", "other-status", "transport"],
)


def _lost_forward_warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelname == "WARNING" and "did not land" in r.getMessage()]


@pytest.mark.parametrize(("end", "body"), _LOST_FORWARD_REPLIES)
@_LOST_FORWARDS
async def test_a_forward_that_failed_while_an_end_landed_settles_the_card_with_that_end_and_logs_the_failure(
    web_env,
    stub_app,
    registered_session: FakeRedis,
    fake_httpx: FakeHttpx,
    monkeypatch,
    caplog: pytest.LogCaptureFixture,
    failure,
    logged,
    end,
    body,
):
    record = await _seed_question()
    fake_httpx.responses.append(failure)
    _ended_during_the_forward(monkeypatch, fake_httpx, record, end)

    with caplog.at_level("WARNING"):
        resp = await _handler(stub_app, _ANSWER)(_answer_request(answer="x"))

    assert resp.status_code == 409
    assert _body(resp) == body
    (frame,) = _settled_frames(registered_session)
    assert {key: frame[key] for key in ("interaction_id", "end")} == {"interaction_id": "int-1", "end": end}
    assert "channel:web:question:int-1" not in registered_session.store
    # The reply names the end; the forward's own failure, which it does not carry, is logged.
    (warning,) = _lost_forward_warnings(caplog)
    assert "int-1" in warning
    assert logged in warning
    assert f"ended during it ({end})" in warning


@_LOST_FORWARDS
async def test_a_forward_that_failed_past_the_deadline_restores_nothing_answers_expired_and_logs_the_failure(
    web_env,
    stub_app,
    registered_session: FakeRedis,
    fake_httpx: FakeHttpx,
    monkeypatch,
    caplog: pytest.LogCaptureFixture,
    failure,
    logged,
):
    record = await _seed_question(deadline_seconds=0.2)
    fake_httpx.responses.append(failure)
    _deadline_passed_during_the_forward(monkeypatch, fake_httpx, record)

    with caplog.at_level("WARNING"):
        resp = await _handler(stub_app, _ANSWER)(_answer_request(answer="x"))

    assert resp.status_code == 409
    assert _body(resp) == {"error": "that question expired", "code": "question_expired"}
    assert "channel:web:question:int-1" not in registered_session.store
    # The card lapses on its own clock: no frame.
    assert _settled_frames(registered_session) == []
    (warning,) = _lost_forward_warnings(caplog)
    assert "int-1" in warning
    assert logged in warning
    assert "deadline passed" in warning


@_LOST_FORWARDS
async def test_a_forward_that_failed_and_whose_restore_raised_logs_the_failure_and_answers_the_restore_error(
    web_env,
    stub_app,
    registered_session: FakeRedis,
    fake_httpx: FakeHttpx,
    monkeypatch,
    caplog: pytest.LogCaptureFixture,
    failure,
    logged,
):
    record = await _seed_question()
    fake_httpx.responses.append(failure)
    held = _held_again_during_the_forward(monkeypatch, fake_httpx, record)

    with caplog.at_level("WARNING"), pytest.raises(RuntimeError, match="already held"):
        await _handler(stub_app, _ANSWER)(_answer_request(answer="x"))

    # The restore's error answers the visitor; the forward's own failure, which it does not carry, is logged.
    (warning,) = _lost_forward_warnings(caplog)
    assert "int-1" in warning
    assert logged in warning
    assert "putting its question back failed" in warning
    assert await claim_question("int-1") == held


async def test_answer_door_404_past_the_deadline_answers_expired_and_leaves_the_card_to_its_own_clock(
    web_env, stub_app, registered_session: FakeRedis, fake_httpx: FakeHttpx, monkeypatch
):
    record = await _seed_question(deadline_seconds=0.2)
    fake_httpx.responses.append(queued_response(404, json={"error": "gone"}))
    _deadline_passed_during_the_forward(monkeypatch, fake_httpx, record)

    resp = await _handler(stub_app, _ANSWER)(_answer_request(answer="x"))

    assert resp.status_code == 409
    assert _body(resp) == {"error": "that question expired", "code": "question_expired"}
    assert _settled_frames(registered_session) == []
    assert "channel:web:question:int-1" not in registered_session.store


async def test_the_answered_frame_takes_the_write_order_gate(
    web_env, stub_app, registered_session: FakeRedis, fake_httpx: FakeHttpx
):
    # Every agent-side append takes the conversation's gate; this frame must take it too,
    # or the reply an answer sets off could XADD ahead of the frame that
    # settles the question the reply is answering.
    await _seed_question()
    fake_httpx.responses.append(queued_response(200, json={"data": {"status": "answered"}}))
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


async def test_answer_non_json_2xx_still_appends(
    web_env, stub_app, registered_session: FakeRedis, fake_httpx: FakeHttpx
):
    # A 2xx whose body is not the envelope is an accepted answer, not a lost claim.
    await _seed_question()
    fake_httpx.responses.append(queued_response(200, text="ok"))
    resp = await _handler(stub_app, _ANSWER)(_answer_request(answer="x"))
    assert resp.status_code == 200
    assert TRANSCRIPT_KEY in registered_session.streams


async def test_answer_2xx_envelope_without_status_still_appends(
    web_env, stub_app, registered_session: FakeRedis, fake_httpx: FakeHttpx
):
    await _seed_question()
    fake_httpx.responses.append(queued_response(200, json=["not", "an", "envelope"]))
    resp = await _handler(stub_app, _ANSWER)(_answer_request(answer="x"))
    assert resp.status_code == 200


async def test_answer_door_other_status_restores_and_raises(
    web_env, stub_app, registered_session: FakeRedis, fake_httpx: FakeHttpx
):
    await _seed_question()
    fake_httpx.responses.append(queued_response(500, text="upstream boom"))
    with pytest.raises(AnswerForwardError, match="HTTP 500"):
        await _handler(stub_app, _ANSWER)(_answer_request(answer="x"))
    assert "channel:web:question:int-1" in registered_session.store


async def test_answer_transport_failure_restores_and_raises(
    web_env, stub_app, registered_session: FakeRedis, fake_httpx: FakeHttpx
):
    await _seed_question()
    fake_httpx.responses.append(httpx.ConnectError("no route to host"))
    with pytest.raises(httpx.HTTPError):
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
async def test_a_stored_callback_outside_the_platform_prefix_is_refused_and_never_posted(
    web_env, stub_app, registered_session: FakeRedis, fake_httpx: FakeHttpx, caplog, stored
):
    # The record is claimed, pinned and refused: nothing is POSTed, the poisoned record is NOT
    # restored, the raise answers 500, and the ERROR log names the host — never the ticket.
    await _seed_question(callback_url=stored)
    with caplog.at_level("ERROR"), pytest.raises(CallbackUrlRefusedError):
        await _handler(stub_app, _ANSWER)(_answer_request(answer="x"))
    assert fake_httpx.calls == []
    assert "channel:web:question:int-1" not in registered_session.store
    refusal = [r for r in caplog.records if "refused" in r.getMessage()]
    assert refusal
    assert "int-1" in refusal[0].getMessage()
    assert "ticket-1" not in refusal[0].getMessage()


async def test_an_answer_with_no_platform_callback_prefix_is_refused(
    web_env, stub_app, registered_session: FakeRedis, fake_httpx: FakeHttpx, caplog
):
    stub_app.interactions.prefix = None
    await _seed_question()
    with caplog.at_level("ERROR"), pytest.raises(CallbackPrefixUnsetError):
        await _handler(stub_app, _ANSWER)(_answer_request(answer="x"))
    assert fake_httpx.calls == []
    assert any("public_base_unset" in r.getMessage() for r in caplog.records)
