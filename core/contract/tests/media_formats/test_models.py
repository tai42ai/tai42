"""A line, a conversion as declared and as read, a place, and the labels of the formats."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import BaseModel, ValidationError

from tai42_contract.interactions.models import MediaKind
from tai42_contract.media_formats import (
    MEDIA_FORMAT_LABELS,
    ConversionLine,
    ConversionPlace,
    ConversionPlaceLine,
    MediaConversion,
    MediaConversionDeclare,
    MediaConversionRecord,
    MediaFormat,
    PlaceConversionsBody,
)

_LINE: dict[str, Any] = {"from_format": "application/pdf", "to_format": "text/plain"}
_DECLARED: dict[str, Any] = {**_LINE, "tool": "acme_ocr"}
_STORED: dict[str, Any] = {
    **_DECLARED,
    "owner": None,
    "file_argument": "document",
    "is_default": True,
    "declared_by": "platform",
    "declared_at": datetime(2026, 1, 1, tzinfo=UTC),
}
_READ: dict[str, Any] = {**_STORED, "loaded": True, "in_reach": False}
_PLACE_LINE: dict[str, Any] = {**_LINE, "tool": "acme_ocr", "loaded": True}

_PAIRS: list[tuple[type[BaseModel], dict[str, Any]]] = [
    (ConversionLine, _LINE),
    (MediaConversionDeclare, _DECLARED),
    (MediaConversionRecord, _STORED),
    (MediaConversion, _READ),
    (ConversionPlaceLine, _PLACE_LINE),
]
# A declaration's formats are its check's to refuse.
_CHECKED_PAIRS = [(model, body) for model, body in _PAIRS if model is not MediaConversionDeclare]

# The types the media ingest accepts where a deployment sets none of its own.
_INGESTED_BY_DEFAULT = {
    "image/png",
    "image/jpeg",
    "image/gif",
    "image/webp",
    "audio/ogg",
    "audio/mpeg",
    "audio/mp4",
    "audio/aac",
    "audio/amr",
    "video/mp4",
    "video/3gpp",
    "video/quicktime",
    "application/pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "text/plain",
    "text/csv",
}


def _refused_fields(model: type[BaseModel], body: dict[str, Any]) -> list[tuple[int | str, ...]]:
    with pytest.raises(ValidationError) as refused:
        model.model_validate(body)
    return [error["loc"] for error in refused.value.errors()]


@pytest.mark.parametrize(("model", "body"), _PAIRS)
def test_a_pair_round_trips_and_refuses_an_unknown_key(model: type[BaseModel], body: dict[str, Any]) -> None:
    parsed = model.model_validate(body)
    assert model.model_validate_json(parsed.model_dump_json()) == parsed
    assert _refused_fields(model, {**body, "note": "x"}) == [("note",)]


@pytest.mark.parametrize(("model", "body"), _CHECKED_PAIRS)
def test_two_equal_formats_are_refused_at_the_to_format(model: type[BaseModel], body: dict[str, Any]) -> None:
    assert _refused_fields(model, {**body, "to_format": body["from_format"]}) == [("to_format",)]


@pytest.mark.parametrize("field", ["from_format", "to_format"])
@pytest.mark.parametrize(
    "value", ["", "pdf", "application/", "/pdf", "a/b/c", "text/plain; charset=utf-8", "text /plain", "text/plain\n"]
)
@pytest.mark.parametrize(("model", "body"), _CHECKED_PAIRS)
def test_a_format_that_is_no_mime_type_is_refused_at_its_field(
    model: type[BaseModel], body: dict[str, Any], field: str, value: str
) -> None:
    assert _refused_fields(model, {**body, field: value}) == [(field,)]


def test_a_declared_conversion_leaves_the_argument_and_the_default_open() -> None:
    declared = MediaConversionDeclare.model_validate(_DECLARED)
    assert declared.file_argument is None
    assert declared.make_default is False


@pytest.mark.parametrize("field", ["loaded", "in_reach"])
def test_loaded_and_in_reach_stand_on_a_conversion_as_read_alone(field: str) -> None:
    assert _refused_fields(MediaConversion, {key: value for key, value in _READ.items() if key != field}) == [(field,)]
    assert _refused_fields(MediaConversionDeclare, {**_DECLARED, field: True}) == [(field,)]
    assert _refused_fields(MediaConversionRecord, {**_STORED, field: True}) == [(field,)]


def test_a_place_is_read_with_its_owners_name_and_the_tool_of_each_line_and_saved_with_the_formats_alone() -> None:
    place = ConversionPlace.model_validate(
        {
            "kind": "routes",
            "name": "alerts",
            "owner": "alice",
            "owner_display_name": "Alice Acme",
            "conversions": [_PLACE_LINE, {**_LINE, "from_format": "text/csv", "tool": None, "loaded": False}],
            "editable": True,
            "target": "tool",
        }
    )
    assert (place.owner, place.owner_display_name) == ("alice", "Alice Acme")
    assert [(line.tool, line.loaded) for line in place.conversions] == [("acme_ocr", True), (None, False)]
    assert PlaceConversionsBody.model_validate({"conversions": [_LINE]}).conversions == [ConversionLine(**_LINE)]
    assert PlaceConversionsBody.model_validate({"conversions": []}).conversions == []
    assert _refused_fields(PlaceConversionsBody, {}) == [("conversions",)]
    assert _refused_fields(PlaceConversionsBody, {"conversions": [_PLACE_LINE]}) == [
        ("conversions", 0, "tool"),
        ("conversions", 0, "loaded"),
    ]


def test_every_type_ingested_by_default_has_a_label_of_its_own() -> None:
    assert set(MEDIA_FORMAT_LABELS) == _INGESTED_BY_DEFAULT
    assert len(set(MEDIA_FORMAT_LABELS.values())) == len(MEDIA_FORMAT_LABELS)


def test_text_is_a_format_of_the_documents() -> None:
    text = MediaFormat(format="text/plain", label=MEDIA_FORMAT_LABELS["text/plain"], kind=MediaKind.DOCUMENT)
    assert text.model_dump(mode="json") == {"format": "text/plain", "label": "Text", "kind": "document"}
