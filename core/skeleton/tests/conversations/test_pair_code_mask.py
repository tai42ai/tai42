"""A record of a multichannel target stores no live pairing code, and its delivery gives the code back."""

from __future__ import annotations

import json
from typing import Any

import pytest
from tai42_contract.conversations import AnswerPart
from tai42_contract.interactions.models import MediaItem, MediaKind

from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus
from tai42_skeleton.conversations.pair_code_mask import (
    PAIR_CODE_MASK,
    delivered_part,
    masked_part,
    masked_text,
    masked_value,
)
from tai42_skeleton.conversations.record_keys import _record_matches
from tai42_skeleton.conversations.turn.outcome import _FailedOutcome, _ResolvedOutcome, _SilentOutcome
from tai42_skeleton.conversations.turn.record import _answer_fields, _new_record, _outcome_record

from .conftest import _channel_route

CODE = "LINK-ABCD1234"
OTHER = "LINK-ZZZZ9999"


def _intake(text: str = "hi", *, multichannel: bool = True, **over: Any) -> ConversationRecord:
    return _new_record(
        route=_channel_route(),
        message_id="m1",
        thread_id="bridge:line:+15550002222",
        client_address="+15550002222",
        caller_principal=None,
        provider_message_id="PID1",
        delivery_status=DeliveryStatus.ACCEPTED,
        inbound_text=text,
        multichannel=multichannel,
        **over,
    )


def _completed(
    outcome: _ResolvedOutcome | _FailedOutcome | _SilentOutcome, *, multichannel: bool = True
) -> ConversationRecord:
    return _outcome_record(
        _intake(multichannel=multichannel),
        outcome,
        _channel_route(),
        locales=(),
        target_action="none",
        target=None,
        unseen_pending=None,
    )


def test_each_code_is_masked_at_its_own_length_and_other_text_stands():
    assert PAIR_CODE_MASK == "LINK-********"
    assert len(PAIR_CODE_MASK) == len(CODE)
    assert masked_text(f"use {CODE} or {OTHER}.") == f"use {PAIR_CODE_MASK} or {PAIR_CODE_MASK}."
    assert masked_text("LINK-ABCD12345 link-abcd1234") == "LINK-ABCD12345 link-abcd1234"


def test_every_text_a_value_holds_is_masked():
    value = {"code": CODE, "more": [f"a {OTHER}", 3, None, {"deep": CODE}], "ok": True}
    assert masked_value(value) == {
        "code": PAIR_CODE_MASK,
        "more": [f"a {PAIR_CODE_MASK}", 3, None, {"deep": PAIR_CODE_MASK}],
        "ok": True,
    }
    assert value["code"] == CODE


def test_a_part_is_masked_once_and_delivered_as_built():
    built = AnswerPart(message=f"send {CODE}")
    stored = masked_part(built)
    assert (stored.message, stored.delivery_text) == (f"send {PAIR_CODE_MASK}", f"send {CODE}")
    assert masked_part(stored) is stored
    assert delivered_part(stored) == built
    plain = AnswerPart(message="hello")
    assert masked_part(plain) is plain
    assert delivered_part(plain) is plain


@pytest.mark.parametrize(
    ("text", "stored", "pairing"),
    [
        (f"here: {CODE}", f"here: {PAIR_CODE_MASK}", True),
        ("/link", "/link", True),
        (" /unlink ", " /unlink ", True),
        ("/link extra", "/link extra", False),
        ("hello", "hello", False),
    ],
)
def test_a_message_is_born_masked_and_stating_whether_it_is_a_pairing_one(text: str, stored: str, pairing: bool):
    record = _intake(text)
    assert (record.inbound_text, record.pairing, record.multichannel) == (stored, pairing, True)


def test_a_submission_is_born_masked():
    record = _intake(f"code: {CODE}", inbound_form={"code": CODE, "size": 3})
    assert record.inbound_form == {"code": PAIR_CODE_MASK, "size": 3}
    assert CODE not in record.model_dump_json()


def test_off_a_multichannel_target_a_code_is_plain_text():
    record = _intake(CODE, multichannel=False, inbound_form={"code": CODE})
    assert (record.inbound_text, record.inbound_form, record.pairing) == (CODE, {"code": CODE}, False)
    completed = _completed(_ResolvedOutcome([AnswerPart(message=CODE)]), multichannel=False)
    assert (completed.answer, completed.answer_parts) == (CODE, None)


def test_one_masked_part_is_kept_and_its_payload_is_the_plain_answer():
    record = _completed(_ResolvedOutcome([AnswerPart(message=f"send {CODE}")]))
    assert record.answer == f"send {PAIR_CODE_MASK}"
    assert record.answer_parts == [AnswerPart(message=f"send {PAIR_CODE_MASK}", delivery_text=f"send {CODE}")]
    payload = record.answer_payload()
    assert (payload.answer, payload.parts) == (f"send {CODE}", None)


def test_several_parts_are_delivered_each_with_its_own_text():
    media = [MediaItem(kind=MediaKind.IMAGE, url="https://cdn.example/i.png")]
    built = [AnswerPart(message=f"welcome {CODE}"), AnswerPart(message="picture", media=media)]
    record = _completed(_ResolvedOutcome(built))
    assert record.answer == f"welcome {PAIR_CODE_MASK}\n\npicture"
    payload = record.answer_payload()
    assert (payload.answer, payload.parts) == (f"welcome {CODE}\n\npicture", built)
    assert "delivery_text" not in payload.model_dump_json()


def test_a_failed_turns_line_goes_out_behind_a_masked_greeting():
    greeting = masked_part(AnswerPart(message=f"welcome {CODE}"))
    record = _completed(_FailedOutcome(error="boom", reply="sorry", leading_parts=(greeting,)))
    assert record.answer_status == "error"
    assert record.answer == f"welcome {PAIR_CODE_MASK}\n\nsorry"
    assert record.answer_payload().answer == f"welcome {CODE}\n\nsorry"


def test_parts_masked_already_are_stored_as_they_are():
    parts = [masked_part(AnswerPart(message=CODE))]
    assert _answer_fields(parts, multichannel=True) == (PAIR_CODE_MASK, parts)


def test_no_view_and_no_search_reaches_the_code():
    record = _completed(_ResolvedOutcome([AnswerPart(message=f"send {CODE}")]))
    for view in (record.view(), record.caller_view()):
        assert view["answer"] == f"send {PAIR_CODE_MASK}"
        served = json.dumps(view)
        assert CODE not in served
        assert "delivery_text" not in served
    assert not _record_matches(record, CODE)


def test_an_outcome_states_whether_the_turns_reply_is_still_to_come():
    greeting = [AnswerPart(message="welcome")]
    assert _completed(_ResolvedOutcome(greeting, reply_pending=True)).reply_pending is True
    assert _completed(_ResolvedOutcome(greeting)).reply_pending is False
