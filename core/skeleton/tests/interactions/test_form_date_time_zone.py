"""A form's date and time without an offset is the clock time of the question's zone, at every door that reads one."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest
from tai42_contract.channels import Channel, ChannelDelivery
from tai42_contract.interactions import AnswerFormat, AnswerMismatchError, InteractionRequest

from tai42_skeleton.interactions import reaction as reaction_module
from tai42_skeleton.interactions.answer_check import check_answer
from tai42_skeleton.interactions.ask.delivery import _sent_part
from tai42_skeleton.interactions.ask.validate import refuse_unrenderable_channel_form
from tai42_skeleton.interactions.form_shapes import form_shape_errors
from tai42_skeleton.interactions.question_format import question_format
from tai42_skeleton.interactions.settings import InteractionsSettings
from tai42_skeleton.interactions.store import InteractionStore
from tai42_skeleton.operations import interactions as ops
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.sessions.actor.asks import AskSite, _ask_event

from .._fakes.caller_identity import deployment_caller
from .._interactions_store import configure_interactions_store

_SCHEMA = {
    "type": "object",
    "properties": {"at": {"type": "string", "format": "date-time"}, "note": {"type": "string"}},
}
_CLOCK = {"at": "2026-07-15T09:30"}
_INSTANT = {"at": "2026-07-15T09:30:00+02:00"}


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch, fake_redis: Any, fake_client_ctx: Any) -> InteractionStore:
    configure_interactions_store(monkeypatch)
    settings = InteractionsSettings()
    for module in (ops, reaction_module):
        monkeypatch.setattr(module, "client_ctx", fake_client_ctx)
        monkeypatch.setattr(module, "interactions_settings", lambda: settings)
    return InteractionStore(settings.key_prefix)


async def _add(store: InteractionStore, redis: Any, *, zone: str | None = "Europe/Paris", **fields: Any) -> None:
    now = datetime.now(UTC)
    later = now + timedelta(hours=1)
    payload = {"schema": _SCHEMA, **fields.pop("payload", {})}
    request = InteractionRequest(
        interaction_id="i1",
        group_id="g1",
        question="When?",
        answer_format=AnswerFormat.FORM,
        format_payload=payload,
        reply_to=store.reply_key("i1"),
        created_at=now,
        timeout_at=later,
        time_zone=zone,
        **({"expiry_at": later} if "mode" in fields else {}),
        **fields,
    )
    await store.add(redis, request, idle_ttl=86400)


async def _recorded(store: InteractionStore, redis: Any) -> Any:
    state = await store.get_state(redis, "i1")
    assert state is not None
    assert state.response is not None
    return state.response.answer


async def test_the_answer_operation_reads_the_clock_in_the_questions_zone(store, fake_redis) -> None:
    await _add(store, fake_redis)
    with deployment_caller():
        await ops.answer_interaction("i1", _CLOCK)
    assert await _recorded(store, fake_redis) == _INSTANT


async def test_a_clock_time_of_a_question_without_a_zone_is_refused(store, fake_redis) -> None:
    await _add(store, fake_redis, zone=None)
    with deployment_caller(), pytest.raises(BadRequestError, match="Enter a date and time with its time zone"):
        await ops.answer_interaction("i1", _CLOCK)


async def test_a_reaction_receives_and_returns_the_questions_clock_as_an_instant(
    store, fake_redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    received: dict[str, Any] = {}

    async def handler(**call: Any) -> dict[str, Any]:
        received.update(call["values"])
        return {"values": {"at": "2026-01-15T10:00"}}

    monkeypatch.setattr(reaction_module, "_run_reaction", handler)
    await _add(
        store,
        fake_redis,
        payload={"reactions": {"field_changed": ["at"]}},
        mode="async",
        continuation_tool="resume",
        continuation_identity="svc-key",
        reaction_tool="react_tool",
    )
    update = await reaction_module.react("i1", {"kind": "field_changed", "field": "at"}, dict(_CLOCK), locale=None)
    assert received == _INSTANT
    assert update["values"] == {"at": "2026-01-15T10:00:00+01:00"}


def test_the_checks_read_the_clock_in_the_questions_zone() -> None:
    zoned = question_format("form", schema=_SCHEMA, time_zone="Europe/Paris")
    assert form_shape_errors(zoned, _CLOCK) == []
    check_answer(zoned, _CLOCK)
    unzoned = question_format("form", schema=_SCHEMA)
    assert [error.field for error in form_shape_errors(unzoned, _CLOCK)] == ["at"]
    with pytest.raises(AnswerMismatchError):
        check_answer(unzoned, _CLOCK)


def test_a_required_date_and_time_left_empty_is_refused_beside_one_read_in_the_questions_zone() -> None:
    at = {"type": "string", "format": "date-time"}
    schema = {"type": "object", "properties": {"at": at, "until": at}, "required": ["until"]}
    demanding = question_format("form", schema=schema, time_zone="Europe/Paris")
    with pytest.raises(AnswerMismatchError, match="This field is required"):
        check_answer(demanding, {**_CLOCK, "until": ""})


def _refuse(zone: str | None, *, schema: dict[str, Any] = _SCHEMA, **flags: bool) -> None:
    channel = cast("Channel", SimpleNamespace(supports_form_delivery=True, **flags))
    refuse_unrenderable_channel_form("sms", channel, schema, "When?", option_fields=(), reacting=False, time_zone=zone)


def test_a_channel_that_reads_a_clock_time_needs_the_asks_zone() -> None:
    with pytest.raises(ValueError, match="set time_zone on the ask") as refused:
        _refuse(None)
    assert str(refused.value) == (
        "channel 'sms' reads a date-time as a clock time without a zone; set time_zone on the ask"
    )
    _refuse("Europe/Paris")
    _refuse(None, supports_form_date_time=True)
    _refuse(None, schema={"type": "object", "properties": {"on": {"type": "string", "format": "date"}}})


def test_an_ask_that_shows_a_field_for_one_date_and_time_is_refused_where_a_clock_time_is_read() -> None:
    shown = {"type": "string", "visibleWhen": {"field": "at", "equals": _INSTANT["at"]}}
    schema = {**_SCHEMA, "properties": {**_SCHEMA["properties"], "note": shown}}
    with pytest.raises(ValueError, match="'note': visibleWhen compares the date-time 'at' with a value"):
        _refuse("Europe/Paris", schema=schema)
    _refuse("Europe/Paris", schema=schema, supports_form_date_time=True)


def test_the_send_record_of_a_form_names_the_zone_it_was_asked_in() -> None:
    now = datetime.now(UTC)
    frame = ChannelDelivery(
        interaction_id="i1",
        question="When?",
        answer_format="form",
        callback_url="https://deploy.example/c",
        timeout_at=now,
        sensitive=False,
        schema=_SCHEMA,
        time_zone="Europe/Paris",
    )
    assert _sent_part(frame).time_zone == "Europe/Paris"


@pytest.mark.parametrize("zone", ["Europe/Paris", None])
def test_a_sessions_ask_event_names_the_zone_its_clock_times_are_read_in(zone: str | None) -> None:
    draft = SimpleNamespace(
        interaction_id="i1",
        shape=SimpleNamespace(question="When?", payload=None, time_zone=zone),
        validation=SimpleNamespace(fmt=AnswerFormat.FORM),
        format_payload={"schema": _SCHEMA},
    )
    event = _ask_event(cast("Any", draft), AskSite(turn=1), datetime.now(UTC))
    assert event["schema"] == _SCHEMA
    assert event.get("time_zone", "none") == (zone or "none")
