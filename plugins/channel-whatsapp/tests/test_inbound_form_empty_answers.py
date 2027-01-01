"""A completed Flow form's empty values: a field left empty is not answered.

Every control of a per-send form starts from its ``init-value`` and the completion payload carries
every field, so a field the participant left empty arrives as its control's empty value (``""`` on
a text control, ``[]`` on a CheckboxGroup or a single-pick ChipsSelector). The decode reads such a
value as no answer: the property is absent from the forwarded answer, as JSON Schema expects of an
optional property, and a required one is then refused as missing.
"""

from __future__ import annotations

from typing import Any

import pytest
from jsonschema import Draft202012Validator
from tai42_contract.channels import InboundAnswerOutcome

from tai42_channel_whatsapp.flows_components import payload_labels
from tai42_channel_whatsapp.inbound.forms import _coerce_form_answer

from .conftest import _FORM_SCHEMA, FakeRedis, _seed_pending_form, ask_token, form_reply_payload, signed_request

pytestmark = pytest.mark.usefixtures("whatsapp_env")


def _decode(schema: dict[str, Any], submitted: dict[str, Any]) -> dict[str, Any]:
    labels = {label: key for key, label in payload_labels(schema["properties"]).items()}
    return _coerce_form_answer({"flow_token": "x", **submitted}, schema, labels)


def _fits(schema: dict[str, Any], answer: dict[str, Any]) -> bool:
    return Draft202012Validator(schema, format_checker=Draft202012Validator.FORMAT_CHECKER).is_valid(answer)


# Each field kind with the empty value its control reports when left empty.
_EMPTY_FIELDS = [
    pytest.param({"type": "integer"}, "", id="integer"),
    pytest.param({"type": "number"}, "", id="number"),
    pytest.param({"type": "string"}, "", id="string"),
    pytest.param({"type": "string", "format": "time"}, "", id="time"),
    pytest.param({"type": "string", "format": "date-time"}, "", id="date-time"),
    pytest.param({"type": "string", "format": "date"}, "", id="date"),
    pytest.param({"type": "string", "pattern": "^[0-9]{4}$"}, "", id="author-pattern"),
    pytest.param({"type": "string", "enum": ["a", "b"], "control": "chips"}, [], id="single-pick-chips"),
    pytest.param({"type": "array", "items": {"type": "string", "enum": ["a", "b"]}}, [], id="multiple-pick"),
]


@pytest.mark.parametrize(("prop", "empty"), _EMPTY_FIELDS)
def test_an_optional_field_left_empty_is_not_answered(prop: dict[str, Any], empty: Any):
    schema = {"type": "object", "properties": {"label": {"type": "string"}, "v": prop}, "required": ["label"]}
    answer = _decode(schema, {"label": "x", "v": empty})
    assert answer == {"label": "x"}
    assert _fits(schema, answer)


@pytest.mark.parametrize(("prop", "empty"), _EMPTY_FIELDS)
def test_a_required_field_left_empty_is_still_refused_as_missing(prop: dict[str, Any], empty: Any):
    schema = {"type": "object", "properties": {"v": prop}, "required": ["v"]}
    answer = _decode(schema, {"v": empty})
    assert answer == {}
    assert not _fits(schema, answer)


@pytest.mark.parametrize(
    ("prop", "raw", "value"),
    [
        pytest.param({"type": "integer"}, "42", 42, id="integer"),
        pytest.param({"type": "integer"}, "-3", -3, id="negative-integer"),
        pytest.param({"type": "number"}, "2.5", 2.5, id="number"),
        pytest.param({"type": "boolean"}, "true", True, id="boolean"),
    ],
)
def test_an_optional_field_with_a_value_is_coerced_to_its_type(prop: dict[str, Any], raw: str, value: Any):
    schema = {"type": "object", "properties": {"v": prop}}
    answer = _decode(schema, {"v": raw})
    assert answer == {"v": value}
    assert _fits(schema, answer)


@pytest.mark.parametrize(
    ("prop", "raw"),
    [
        pytest.param({"type": "integer"}, "abc", id="integer"),
        pytest.param({"type": "integer"}, "4.2", id="decimal-in-integer"),
        pytest.param({"type": "number"}, "abc", id="number"),
        pytest.param({"type": "number"}, " ", id="number-blank"),
    ],
)
def test_an_optional_field_with_a_non_number_is_still_forwarded_raw_and_refused(prop: dict[str, Any], raw: str):
    schema = {"type": "object", "properties": {"v": prop}}
    answer = _decode(schema, {"v": raw})
    assert answer == {"v": raw}
    assert not _fits(schema, answer)


async def test_a_form_with_its_optional_number_fields_left_empty_is_answered_without_them(
    handler, channels, fake_redis: FakeRedis
):
    # Every optional field of the ask left as its control reports it empty; only the required text answered.
    await _seed_pending_form()
    channels.inbound_outcome = InboundAnswerOutcome.FORWARDED

    reply = {"flow_token": ask_token("int-1"), "note": "looks good", "level": "", "ratio": "", "agree": False}
    result = await handler(signed_request(form_reply_payload(reply)))

    assert result.status_code == 200
    answer = channels.inbound_calls[0].answer
    assert answer == {"note": "looks good", "agree": False}
    assert _fits(_FORM_SCHEMA, answer)


def test_an_optional_range_left_empty_is_not_answered():
    # A ``rangeStart`` pair drawn as one range control reports both ends unpicked as empty strings.
    schema = {
        "type": "object",
        "properties": {
            "start": {"type": "string", "format": "date", "title": "From"},
            "end": {"type": "string", "format": "date", "rangeStart": "start", "title": "To"},
        },
    }
    answer = _decode(schema, {"From": {"start-date": "", "end-date": ""}})
    assert answer == {}
    assert _fits(schema, answer)
