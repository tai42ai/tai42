"""Validator tests for the durable ``InteractionRequest`` — per-answer-format payload,
the async park discipline, ``SuspendedInteraction``, ``ResumeBuffered``, the ``check_ask_timing`` guard and the
``Ask`` signature, plus naive-datetime rejection."""

from __future__ import annotations

import inspect
import json
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest
from pydantic import ValidationError

from tai42_contract.interactions.asker import Ask, check_ask_timing
from tai42_contract.interactions.continuation import DeliveryAddress
from tai42_contract.interactions.models import (
    QUESTION_MAX_CHARS,
    AnswerFormat,
    InteractionRequest,
    ResumeBuffered,
    ResumeHandedOff,
    SuspendedInteraction,
)


def _now() -> datetime:
    return datetime.now(UTC)


def _interaction(**overrides: Any) -> InteractionRequest:
    base: dict[str, Any] = {
        "interaction_id": "i1",
        "group_id": "g1",
        "question": "?",
        "reply_to": "ch",
        "created_at": _now(),
        "timeout_at": _now(),
    }
    base.update(overrides)
    return InteractionRequest(**base)


def test_interaction_select_valid():
    req = _interaction(answer_format=AnswerFormat.SELECT, format_payload={"options": ["a", "b"]})
    assert req.answer_format is AnswerFormat.SELECT


def test_interaction_select_requires_options():
    with pytest.raises(ValueError, match=r"non-empty options"):
        _interaction(answer_format=AnswerFormat.SELECT, format_payload={"options": []})
    with pytest.raises(ValueError, match=r"non-empty options"):
        _interaction(answer_format=AnswerFormat.SELECT, format_payload=None)


def test_interaction_form_valid():
    req = _interaction(answer_format=AnswerFormat.FORM, format_payload={"schema": {"type": "object"}})
    assert req.answer_format is AnswerFormat.FORM


def test_interaction_form_requires_schema():
    with pytest.raises(ValueError, match=r"requires a schema"):
        _interaction(answer_format=AnswerFormat.FORM, format_payload={})


def test_interaction_question_at_cap_accepted():
    at_cap = "q" * QUESTION_MAX_CHARS
    assert _interaction(question=at_cap).question == at_cap


def test_interaction_question_over_cap_raises():
    # The question is stored verbatim into the state hash + group stream, so an
    # over-cap value is refused loudly rather than persisted unbounded.
    with pytest.raises(ValueError, match=f"question must be at most {QUESTION_MAX_CHARS}"):
        _interaction(question="q" * (QUESTION_MAX_CHARS + 1))


def test_interaction_text_valid_no_payload():
    assert _interaction(answer_format=AnswerFormat.TEXT).format_payload is None


def test_interaction_text_forbids_non_options_payload():
    # TEXT carries no payload EXCEPT an optional ``options`` list; any other key is refused.
    with pytest.raises(ValueError, match=r"carries only optional options"):
        _interaction(answer_format=AnswerFormat.TEXT, format_payload={"x": 1})


def test_interaction_text_allows_suggested_reply_options():
    # TEXT MAY carry ``options`` as suggested replies — a tap submits the option's own text
    # as the free-text answer (which stays unconstrained), unlike SELECT's required set.
    req = _interaction(answer_format=AnswerFormat.TEXT, format_payload={"options": ["ok", "later"]})
    assert req.format_payload == {"options": ["ok", "later"]}


def test_interaction_text_options_must_be_non_empty_when_present():
    with pytest.raises(ValueError, match=r"non-empty list when present"):
        _interaction(answer_format=AnswerFormat.TEXT, format_payload={"options": []})


def test_interaction_confirm_forbids_non_wording_payload():
    # CONFIRM carries no payload EXCEPT an optional ``wording``; any other key refuses.
    with pytest.raises(ValueError, match=r"carries only optional wording"):
        _interaction(answer_format=AnswerFormat.CONFIRM, format_payload={"x": 1})


def test_interaction_confirm_accepts_no_payload():
    assert _interaction(answer_format=AnswerFormat.CONFIRM).format_payload is None


def test_interaction_external_valid():
    req = _interaction(answer_format=AnswerFormat.EXTERNAL, format_payload={"url": "https://sign.example/abc"})
    assert req.answer_format is AnswerFormat.EXTERNAL


def test_interaction_external_requires_url():
    # Missing, empty, and non-str url are all rejected.
    with pytest.raises(ValueError, match=r"non-empty string url"):
        _interaction(answer_format=AnswerFormat.EXTERNAL, format_payload={})
    with pytest.raises(ValueError, match=r"non-empty string url"):
        _interaction(answer_format=AnswerFormat.EXTERNAL, format_payload={"url": ""})
    with pytest.raises(ValueError, match=r"non-empty string url"):
        _interaction(answer_format=AnswerFormat.EXTERNAL, format_payload={"url": 123})
    with pytest.raises(ValueError, match=r"non-empty string url"):
        _interaction(answer_format=AnswerFormat.EXTERNAL, format_payload=None)


@pytest.mark.parametrize("control", ["chips", "dropdown", "radio"])
def test_a_form_whose_choice_field_has_no_list_is_no_question(control: str):
    schema = {"type": "object", "properties": {"where": {"type": "string", "control": control}}}
    with pytest.raises(ValueError, match=f"'where' has control '{control}' and no choice list"):
        _interaction(answer_format=AnswerFormat.FORM, format_payload={"schema": schema})
    sent = {"schema": schema, "data": {"options": {"where": [{"value": "a"}]}}}
    assert _interaction(answer_format=AnswerFormat.FORM, format_payload=sent).format_payload == sent


def test_interaction_select_accepts_a_wording_choice_label():
    req = _interaction(
        answer_format=AnswerFormat.SELECT,
        format_payload={"options": ["a", "b"], "wording": {"choice": {"label": "Choose one"}}},
    )
    assert req.format_payload == {"options": ["a", "b"], "wording": {"choice": {"label": "Choose one"}}}


def test_interaction_select_wording_choice_label_must_be_non_blank():
    with pytest.raises(ValueError, match=r"wording.choice.label must be non-blank when set"):
        _interaction(
            answer_format=AnswerFormat.SELECT,
            format_payload={"options": ["a"], "wording": {"choice": {"label": "   "}}},
        )


def test_interaction_select_still_refuses_a_stray_key():
    with pytest.raises(ValueError, match=r"carries only options and an optional wording"):
        _interaction(answer_format=AnswerFormat.SELECT, format_payload={"options": ["a"], "pages": []})


def test_interaction_form_accepts_a_wording_form_chapter():
    req = _interaction(
        answer_format=AnswerFormat.FORM,
        format_payload={
            "schema": {"type": "object"},
            "wording": {"form": {"title": "Formulario", "open": "Fill it in", "cancel": "Never mind", "submit": "Go"}},
        },
    )
    assert req.format_payload is not None
    assert req.format_payload["wording"]["form"]["open"] == "Fill it in"
    assert req.format_payload["wording"]["form"]["title"] == "Formulario"


def test_interaction_form_refuses_malformed_wording_form():
    with pytest.raises(ValueError, match=r"Extra inputs are not permitted"):
        _interaction(
            answer_format=AnswerFormat.FORM,
            format_payload={"schema": {"type": "object"}, "wording": {"form": {"nope": "x"}}},
        )
    with pytest.raises(ValueError, match=r"wording.form must set at least one member"):
        _interaction(
            answer_format=AnswerFormat.FORM,
            format_payload={"schema": {"type": "object"}, "wording": {"form": {}}},
        )


def test_interaction_form_refuses_a_member_it_cannot_draw():
    # A form draws its form chapter; a non-form answer control never rides a form.
    with pytest.raises(ValueError, match=r"form answer_format draws no wording.answer.open"):
        _interaction(
            answer_format=AnswerFormat.FORM,
            format_payload={"schema": {"type": "object"}, "wording": {"answer": {"open": "Answer"}}},
        )


def test_interaction_form_submit_refused_with_pages():
    schema = {"type": "object", "properties": {"name": {"type": "string"}}}
    with pytest.raises(ValueError, match=r"wording.form.submit is refused with pages"):
        _interaction(
            answer_format=AnswerFormat.FORM,
            format_payload={
                "schema": schema,
                "pages": [{"title": "Step", "elements": [{"kind": "field", "name": "name"}]}],
                "wording": {"form": {"submit": "Go"}},
            },
        )


def test_interaction_text_accepts_a_wording_reply_hint():
    req = _interaction(
        answer_format=AnswerFormat.TEXT, format_payload={"wording": {"answer": {"reply_hint": "Type your reply"}}}
    )
    assert req.format_payload == {"wording": {"answer": {"reply_hint": "Type your reply"}}}


def test_interaction_text_refuses_a_member_it_cannot_draw():
    with pytest.raises(ValueError, match=r"text answer_format draws no wording.answer.open"):
        _interaction(answer_format=AnswerFormat.TEXT, format_payload={"wording": {"answer": {"open": "Answer"}}})


def test_interaction_confirm_accepts_wording_answer_controls():
    req = _interaction(
        answer_format=AnswerFormat.CONFIRM,
        format_payload={"wording": {"answer": {"open": "Answer here", "confirm": "Yes, do it"}}},
    )
    assert req.format_payload == {"wording": {"answer": {"open": "Answer here", "confirm": "Yes, do it"}}}


def test_interaction_confirm_refuses_a_member_it_cannot_draw():
    with pytest.raises(ValueError, match=r"confirm answer_format draws no wording.answer.reply_hint"):
        _interaction(answer_format=AnswerFormat.CONFIRM, format_payload={"wording": {"answer": {"reply_hint": "Type"}}})


def test_interaction_external_accepts_wording_answer_controls():
    req = _interaction(
        answer_format=AnswerFormat.EXTERNAL,
        format_payload={"url": "https://sign.example/abc", "wording": {"answer": {"open": "Open to answer"}}},
    )
    assert req.format_payload is not None
    assert req.format_payload["wording"]["answer"]["open"] == "Open to answer"


def test_interaction_channel_defaults_none_and_round_trips():
    assert _interaction().channel is None
    req = _interaction(channel="telegram")
    assert req.channel == "telegram"
    assert InteractionRequest.model_validate(req.model_dump()).channel == "telegram"


def test_interaction_audience_defaults_none_and_json_round_trips():
    # Omitting audience yields None, and that None survives a
    # model_dump_json/model_validate_json round-trip (the store persists via
    # model_dump_json).
    assert _interaction().audience is None
    default = InteractionRequest.model_validate_json(_interaction().model_dump_json())
    assert default.audience is None


def test_interaction_audience_explicit_json_round_trips():
    # An explicit audience and its kind serialize to JSON and reload unchanged.
    req = _interaction(audience="user-42", audience_kind="service")
    assert (req.audience, req.audience_kind) == ("user-42", "service")
    restored = InteractionRequest.model_validate_json(req.model_dump_json())
    assert (restored.audience, restored.audience_kind) == ("user-42", "service")


@pytest.mark.parametrize(
    "fields", [{"audience": "user-42"}, {"audience_kind": "human"}], ids=["no-kind", "no-audience"]
)
def test_interaction_audience_kind_is_set_exactly_when_audience_is(fields: dict[str, str]) -> None:
    with pytest.raises(ValidationError, match="audience_kind is set exactly when audience is"):
        _interaction(**fields)


def test_interaction_recipient_defaults_none_and_json_round_trips():
    # Omitting recipient yields None, surviving the store's model_dump_json round-trip.
    assert _interaction().recipient is None
    default = InteractionRequest.model_validate_json(_interaction().model_dump_json())
    assert default.recipient is None


def test_interaction_recipient_explicit_json_round_trips():
    # An explicit delivery address serializes to JSON and reloads unchanged.
    req = _interaction(recipient="+15551234567")
    assert req.recipient == "+15551234567"
    restored = InteractionRequest.model_validate_json(req.model_dump_json())
    assert restored.recipient == "+15551234567"


def test_interaction_origin_defaults_none_and_json_round_trips():
    # Omitting origin yields None, surviving the store's model_dump_json round-trip.
    assert _interaction().origin is None
    default = InteractionRequest.model_validate_json(_interaction().model_dump_json())
    assert default.origin is None


def test_interaction_origin_explicit_json_round_trips():
    # An explicit run origin serializes to JSON and reloads unchanged.
    req = _interaction(origin="run-abc123")
    assert req.origin == "run-abc123"
    restored = InteractionRequest.model_validate_json(req.model_dump_json())
    assert restored.origin == "run-abc123"


# === interactions/models.py — InteractionRequest async park =================


def test_interaction_sync_default_carries_no_async_fields():
    # The default mode is sync, and no continuation fields or expiry are set: every
    # existing sync caller stays valid without touching the async surface.
    req = _interaction()
    assert req.mode == "sync"
    assert req.continuation_tool is None
    assert req.continuation_identity is None
    assert req.expiry_at is None


def test_interaction_async_with_continuation_valid_and_json_round_trips():
    req = _interaction(
        mode="async",
        continuation_tool="resume_tool",
        continuation_identity="svc-key-1",
        expiry_at=_now(),
    )
    assert req.mode == "async"
    assert req.continuation_tool == "resume_tool"
    assert req.continuation_identity == "svc-key-1"
    restored = InteractionRequest.model_validate_json(req.model_dump_json())
    assert restored.mode == "async"
    assert restored.continuation_tool == "resume_tool"
    assert restored.continuation_identity == "svc-key-1"
    assert restored.expiry_at == req.expiry_at


def test_interaction_async_missing_continuation_tool_raises_naming_it():
    with pytest.raises(ValueError, match=r"continuation_tool"):
        _interaction(mode="async", continuation_identity="svc-key-1")


def test_interaction_async_missing_continuation_identity_raises_naming_it():
    with pytest.raises(ValueError, match=r"continuation_identity"):
        _interaction(mode="async", continuation_tool="resume_tool")


def test_interaction_sync_with_continuation_tool_raises_naming_it():
    with pytest.raises(ValueError, match=r"continuation_tool"):
        _interaction(continuation_tool="resume_tool")


def test_interaction_sync_with_continuation_identity_raises_naming_it():
    with pytest.raises(ValueError, match=r"continuation_identity"):
        _interaction(continuation_identity="svc-key-1")


# === the ``to`` addressing matrix ==========================================


def _caller(**overrides: Any) -> InteractionRequest:
    """A valid async caller request; ``overrides`` mutate one field to probe a rule."""
    base: dict[str, Any] = {
        "to": "caller",
        "mode": "async",
        "continuation_tool": "resume_tool",
        "continuation_identity": "svc-key-1",
        "expiry_at": _now(),
    }
    base.update(overrides)
    return _interaction(**base)


def test_caller_ask_valid_defaults_to_user_elsewhere():
    assert _interaction().to == "user"
    req = _caller()
    assert req.to == "caller"


def test_caller_ask_forbids_sync_mode():
    with pytest.raises(ValueError, match=r"to='caller' requires mode='async'"):
        _interaction(to="caller", mode="sync")


def test_caller_ask_requires_question_or_payload():
    # Empty question with no payload leaves the resolving run nothing to act on.
    with pytest.raises(ValueError, match=r"requires a question or a payload"):
        _caller(question="")
    # A payload substitutes for an empty question.
    req = _caller(question="", payload={"intent": "review"})
    assert req.payload == {"intent": "review"}


def test_user_ask_forbids_payload():
    with pytest.raises(ValueError, match=r"payload is only valid with to='caller'"):
        _interaction(payload={"x": 1})


def test_user_ask_forbids_free_format():
    with pytest.raises(ValueError, match=r"answer_format 'free' is only valid with to='caller'"):
        _interaction(answer_format=AnswerFormat.FREE)


def test_session_ask_admits_a_payload_and_the_free_format():
    req = _interaction(session="s1", question="", payload={"intent": "review"}, answer_format=AnswerFormat.FREE)
    assert (req.session, req.payload, req.answer_format) == ("s1", {"intent": "review"}, AnswerFormat.FREE)


def test_session_ask_requires_question_or_payload():
    with pytest.raises(ValueError, match=r"a session's ask requires a question or a payload"):
        _interaction(session="s1", question="")


def test_interaction_key_and_session_round_trip_and_default_to_none():
    assert (_interaction().key, _interaction().session) == (None, None)
    req = _interaction(key="key-1", session="s1")
    restored = InteractionRequest.model_validate_json(req.model_dump_json())
    assert (restored.key, restored.session) == ("key-1", "s1")


def test_caller_ask_allows_free_format_and_optional_schema():
    assert _caller(answer_format=AnswerFormat.FREE).answer_format is AnswerFormat.FREE
    req = _caller(answer_format=AnswerFormat.FREE, format_payload={"schema": {"type": "object"}})
    assert req.format_payload == {"schema": {"type": "object"}}


def test_free_format_payload_rejects_extra_keys():
    with pytest.raises(ValueError, match=r"free answer_format payload carries only an optional schema"):
        _caller(answer_format=AnswerFormat.FREE, format_payload={"schema": {}, "bogus": 1})


def test_on_expiry_defaults_to_kill_and_round_trips():
    assert _interaction().on_expiry == "kill"
    req = _caller(on_expiry="resume")
    restored = InteractionRequest.model_validate_json(req.model_dump_json())
    assert restored.on_expiry == "resume"


def test_delivery_and_run_delivery_id_round_trip_as_a_delivery_address():
    address = DeliveryAddress(tool="deliver_tool", context={"route_name": "chat"})
    req = _caller(run_delivery_id="rid-1", delivery=address)
    restored = InteractionRequest.model_validate_json(req.model_dump_json())
    assert restored.run_delivery_id == "rid-1"
    assert restored.delivery == address


def test_a_stored_delivery_of_another_shape_fails_to_decode():
    stored = json.loads(_caller(run_delivery_id="rid-1").model_dump_json())
    stored["delivery"] = ["deliver_tool", {"route_name": "chat"}]
    with pytest.raises(ValidationError, match="delivery"):
        InteractionRequest.model_validate(stored)


def test_delivery_defaults_none_for_a_receiverless_run():
    req = _caller()
    assert req.delivery is None
    assert req.run_delivery_id is None


def test_chain_keys_default_empty_and_json_round_trip_in_order():
    assert _caller().chain_keys == []
    req = _caller(chain_keys=["tai42:chained-park:outer", "tai42:chained-park:inner"])
    restored = InteractionRequest.model_validate_json(req.model_dump_json())
    assert restored.chain_keys == ["tai42:chained-park:outer", "tai42:chained-park:inner"]


# === interactions/models.py — SuspendedInteraction ==========================


def test_suspended_interaction_constructs_and_json_round_trips():
    s = SuspendedInteraction(interaction_id="i1", expiry_at=_now())
    assert s.interaction_id == "i1"
    restored = SuspendedInteraction.model_validate_json(s.model_dump_json())
    assert restored.interaction_id == "i1"
    assert restored.expiry_at == s.expiry_at


def test_resume_buffered_json_round_trips_with_who_resumes_the_step_and_its_deadline():
    paris = timezone(timedelta(hours=1))
    given = datetime(2030, 1, 2, 13, 0, tzinfo=paris)
    buffered = ResumeBuffered(remaining_ids=["i2"], resume_owner="resume_probe", expiry_at=given)
    assert buffered.expiry_at is not None
    assert (buffered.expiry_at, buffered.expiry_at.tzinfo) == (given, UTC)
    assert ResumeBuffered.model_validate_json(buffered.model_dump_json()) == buffered


def test_resume_buffered_names_no_owner_and_no_deadline_by_default():
    buffered = ResumeBuffered(remaining_ids=["i2"])
    assert (buffered.resume_owner, buffered.expiry_at) == (None, None)


def test_resume_buffered_rejects_a_naive_deadline():
    with pytest.raises(ValidationError, match="timezone-aware"):
        ResumeBuffered(remaining_ids=["i2"], expiry_at=datetime(2030, 1, 2))


def test_a_resume_buffered_with_no_question_open_still_waits_to_its_deadline():
    waits = ResumeBuffered(resume_owner="resume_probe", expiry_at=datetime(2030, 1, 2, tzinfo=UTC))
    assert (waits.remaining_ids, waits.expiry_at) == ([], datetime(2030, 1, 2, tzinfo=UTC))
    assert waits != ResumeHandedOff()


def test_a_resume_handed_off_holds_nothing():
    assert ResumeHandedOff.model_validate_json(ResumeHandedOff().model_dump_json()) == ResumeHandedOff()
    with pytest.raises(ValidationError):
        ResumeHandedOff.model_validate({"remaining_ids": []})


def test_suspended_interaction_expiry_defaults_none():
    assert SuspendedInteraction(interaction_id="i1").expiry_at is None


def test_suspended_interaction_ids_default_to_the_single_id():
    s = SuspendedInteraction(interaction_id="i1")
    assert s.interaction_ids == ["i1"]
    assert s.caller_interaction_ids == []


def test_suspended_interaction_carries_the_caller_subset():
    s = SuspendedInteraction(interaction_id="i1", interaction_ids=["i1"], caller_interaction_ids=["i1"])
    restored = SuspendedInteraction.model_validate_json(s.model_dump_json())
    assert restored.interaction_ids == ["i1"]
    assert restored.caller_interaction_ids == ["i1"]


def test_suspended_interaction_merged_step_lists_survive():
    # A driver surfacing a whole step at one tool face merges the per-ask lists.
    s = SuspendedInteraction(
        interaction_id="i1",
        interaction_ids=["i1", "i2", "i3"],
        caller_interaction_ids=["i2"],
    )
    assert s.interaction_ids == ["i1", "i2", "i3"]
    assert s.caller_interaction_ids == ["i2"]


def test_suspended_interaction_requires_interaction_id():
    with pytest.raises(ValueError, match=r"interaction_id"):
        SuspendedInteraction()  # type: ignore[call-arg]


def test_suspended_interaction_rejects_naive_expiry_at():
    # A naive ``expiry_at`` would raise TypeError when compared against an aware
    # ``now()`` by the expiry reaper; the validator refuses it at construction.
    with pytest.raises(ValueError, match=r"timezone-aware"):
        SuspendedInteraction(interaction_id="i1", expiry_at=datetime(2026, 1, 1, 12, 0))


def test_suspended_interaction_expiry_at_normalized_to_utc():
    plus2 = timezone(timedelta(hours=2))
    s = SuspendedInteraction(
        interaction_id="i1",
        expiry_at=datetime(2026, 1, 1, 12, 0, tzinfo=plus2),
    )
    assert s.expiry_at is not None
    assert s.expiry_at.tzinfo == UTC
    assert s.expiry_at.hour == 10


# === interactions/asker.py — check_ask_timing + Ask signature ===========


def test_check_ask_timing_allows_timeout_only():
    check_ask_timing(timeout=5.0, expiry_at=None)


def test_check_ask_timing_allows_expiry_only():
    check_ask_timing(timeout=None, expiry_at=_now())


def test_check_ask_timing_allows_neither():
    check_ask_timing(timeout=None, expiry_at=None)


def test_check_ask_timing_rejects_both():
    with pytest.raises(ValueError, match=r"mutually exclusive"):
        check_ask_timing(timeout=5.0, expiry_at=_now())


def test_ask_signature_has_keyword_only_mode_and_expiry():
    params = inspect.signature(Ask.__call__).parameters
    assert params["mode"].kind is inspect.Parameter.KEYWORD_ONLY
    assert params["mode"].default == "sync"
    assert params["expiry_at"].kind is inspect.Parameter.KEYWORD_ONLY
    assert params["expiry_at"].default is None


# === interactions — InteractionRequest naive-datetime rejection =============


def test_interaction_rejects_naive_created_at():
    with pytest.raises(ValueError, match=r"timezone-aware"):
        _interaction(created_at=datetime(2026, 1, 1))


def test_interaction_rejects_naive_timeout_at():
    with pytest.raises(ValueError, match=r"timezone-aware"):
        _interaction(timeout_at=datetime(2026, 1, 1))


def test_interaction_datetime_normalized_to_utc():
    plus2 = timezone(timedelta(hours=2))
    req = _interaction(created_at=datetime(2026, 1, 1, 12, 0, tzinfo=plus2))
    assert req.created_at.tzinfo == UTC
    assert req.created_at.hour == 10


def test_interaction_rejects_naive_expiry_at():
    with pytest.raises(ValueError, match=r"timezone-aware"):
        _interaction(mode="async", continuation_tool="t", continuation_identity="k", expiry_at=datetime(2026, 1, 1))


def test_interaction_async_missing_expiry_at_raises_naming_it():
    # An async park without an ``expiry_at`` is never expiry-indexed, so the reaper
    # could never fire its continuation — the validator refuses it, naming the field.
    with pytest.raises(ValueError, match=r"expiry_at"):
        _interaction(mode="async", continuation_tool="t", continuation_identity="k")


def test_interaction_expiry_at_normalized_to_utc():
    plus2 = timezone(timedelta(hours=2))
    req = _interaction(
        mode="async",
        continuation_tool="t",
        continuation_identity="k",
        expiry_at=datetime(2026, 1, 1, 12, 0, tzinfo=plus2),
    )
    assert req.expiry_at is not None
    assert req.expiry_at.tzinfo == UTC
    assert req.expiry_at.hour == 10


def test_interaction_form_refuses_a_range_start_naming_an_undeclared_property():
    schema = {"type": "object", "properties": {"end": {"type": "string", "format": "date", "rangeStart": "ghost"}}}
    with pytest.raises(ValidationError, match="rangeStart names undeclared property 'ghost'"):
        _interaction(answer_format=AnswerFormat.FORM, format_payload={"schema": schema})


def test_interaction_form_refuses_a_time_of_on_a_field_that_is_not_a_time():
    schema = {
        "type": "object",
        "properties": {
            "start": {"type": "string", "format": "date"},
            "end": {"type": "string", "format": "date", "rangeStart": "start"},
            "note": {"type": "string", "timeOf": "end"},
        },
    }
    with pytest.raises(ValidationError, match="property 'note' carries timeOf but is not a time property"):
        _interaction(answer_format=AnswerFormat.FORM, format_payload={"schema": schema})


def test_interaction_carries_the_route_its_delivery_is_made_on():
    assert _interaction().route_name is None
    asked = _interaction(route_name="chat-line", sender_identity="+15550001111")
    restored = InteractionRequest.model_validate_json(asked.model_dump_json())
    assert (restored.route_name, restored.sender_identity) == ("chat-line", "+15550001111")
