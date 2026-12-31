"""The value-free rendering of a pydantic refusal: the declared field path beside the rule."""

from __future__ import annotations

import inspect
import subprocess
import sys
from typing import Any, Literal, cast

import pytest
from pydantic import BaseModel, TypeAdapter, ValidationError, field_validator, model_validator

from tai42_kit.model_refusals import refusals_text, refused_fields_text, unknown_field_text
from tai42_kit.utils.data import load_manifest, parse_manifest_expanded


def test_refusals_text_renders_a_refusal_of_any_validated_annotation() -> None:
    with pytest.raises(ValidationError) as excinfo:
        TypeAdapter(list[str]).validate_python(["a", 5])
    assert refusals_text(list[str], excinfo.value) == "1: Input should be a valid string"
    with pytest.raises(ValidationError) as excinfo:
        TypeAdapter(list[str]).validate_python("secret-value")
    assert refusals_text(list[str], excinfo.value) == "Input should be a valid list"


def test_an_undeclared_key_is_refused_by_its_place() -> None:
    class Body(BaseModel, extra="forbid"):
        name: str = ""

    given = {"nmae": "x"}
    with pytest.raises(ValidationError) as excinfo:
        Body.model_validate(given)
    assert unknown_field_text("nmae") == "unknown field nmae"
    assert refusals_text(Body, excinfo.value, given=given) == unknown_field_text("nmae")


class _Row(BaseModel):
    count: int


async def _call(limit: int, rows: list[_Row] | None = None, **extra: int) -> None:
    """A call whose signature the refused arguments were validated as."""


def test_refusals_text_steps_through_a_signatures_parameters_and_stops_at_a_key_it_does_not_name() -> None:
    with pytest.raises(ValidationError) as excinfo:
        TypeAdapter(cast(Any, _call)).validate_python(
            {"rows": [{"count": 1}, {"count": "secret-value"}], "secret-key": "x"}
        )
    assert refusals_text(inspect.signature(_call, eval_str=True), excinfo.value) == (
        "limit: Missing required argument; "
        "rows.1.count: Input should be a valid integer, unable to parse string as an integer; "
        "Input should be a valid integer, unable to parse string as an integer"
    )


_MARKER = "!ENV ${STORED}"
_TWICE = [{"title": "a"}, {"title": "a"}]


class _Block(BaseModel, extra="forbid"):
    title: str
    command: list[str] = []
    limit: int = 0
    host: str = ""
    level: Literal["low", "high"] = "low"

    @model_validator(mode="after")
    def _known_command(self) -> _Block:
        if self.command[:1] == ["unknown"]:
            raise ValueError(f"no command {self.command}")
        return self

    @model_validator(mode="after")
    def _no_field_in_the_host(self) -> _Block:
        if self.host.startswith("{"):
            raise ValueError(f"no field {self.host[1:].partition('}')[0]}")
        return self

    @model_validator(mode="after")
    def _no_level_of_the_mute(self) -> _Block:
        if self.title == "mute":
            raise ValueError(f"no level {self.level}")
        return self


class _Kind(BaseModel, extra="forbid"):
    kind: Literal["x", "y"]


class _Document(BaseModel, extra="forbid"):
    blocks: list[_Block] = []
    limits: dict[str, int] = {}
    named: dict[str, _Block] = {}
    mode: str = "a"
    enabled: bool = False
    level: Literal["low", "high"] = "low"
    count: int = 0
    size: int | Literal["any"] = 0
    kinds: list[_Kind] = []
    numbers: list[int] = []

    @field_validator("mode")
    @classmethod
    def _known_mode(cls, mode: str) -> str:
        if mode != "a":
            raise ValueError(f"no mode {mode!r}")
        return mode

    @model_validator(mode="after")
    def _titles_once(self) -> _Document:
        titles = [block.title for block in self.blocks]
        for title in titles:
            if titles.count(title) > 1:
                raise ValueError(f"duplicate title {title!r}")
        return self


def _refused(written: dict[str, Any], resolved: dict[str, Any]) -> str:
    with pytest.raises(ValidationError) as excinfo:
        _Document.model_validate(resolved)
    return refusals_text(_Document, excinfo.value, given=written, markers=True)


@pytest.mark.parametrize(
    ("written", "resolved", "text"),
    [
        pytest.param(
            {"blocks": [{"title": "a", _MARKER: 1}]},
            {"blocks": [{"title": "a", "s3cr3t": 1}]},
            "blocks.0: Extra inputs are not permitted",
            id="a marker's key",
        ),
        pytest.param(
            {"blocks": [{_MARKER: 1, "titel": "a"}]},
            {"blocks": [{"s3cr3t": 1, "titel": "a"}]},
            "blocks.0.title: Field required; unknown field blocks.0.titel",
            id="a written key and a missing field beside a marker's key",
        ),
        pytest.param(
            {"mode": _MARKER},
            {"mode": "s3cr3t"},
            "mode: the value is refused (value_error)",
            id="a marker's value a validator quotes",
        ),
        pytest.param(
            {"blocks": [{"title": "a", "command": ["unknown", _MARKER]}]},
            {"blocks": [{"title": "a", "command": ["unknown", "s3cr3t"]}]},
            "blocks.0: the value is refused (value_error)",
            id="a block that holds a marker's value",
        ),
        pytest.param(
            {"blocks": [{"title": "a", "limit": _MARKER}]},
            {"blocks": [{"title": "a", "limit": "s3cr3t"}]},
            "blocks.0.limit: Input should be a valid integer, unable to parse string as an integer",
            id="a marker's value a type refuses",
        ),
        pytest.param(
            {"named": {_MARKER: {"title": "a", "command": ["unknown", _MARKER]}}},
            {"named": {"s3cr3t": {"title": "a", "command": ["unknown", "s3cr3t"]}}},
            "named: the value is refused (value_error)",
            id="a value under a marker's key",
        ),
        pytest.param(
            {"mode": "b", "limits": {"x": _MARKER}},
            {"mode": "b", "limits": {"x": 1}},
            "mode: Value error, no mode 'b'",
            id="a written value beside a marker's",
        ),
        pytest.param(
            {"named": {_MARKER: {"title": "a"}, "b": {"title": "b", "limit": "x"}}, "limits": {"x": [1]}},
            {"named": {"s3cr3t": {"title": "a"}, "b": {"title": "b", "limit": "x"}}, "limits": {"x": [1]}},
            "limits.x: Input should be a valid integer; "
            "named.b.limit: Input should be a valid integer, unable to parse string as an integer",
            id="a written key of a map",
        ),
        pytest.param(
            {"named": {"b": {"title": "b", "limit": _MARKER}}},
            {"named": {"b": {"title": "b", "limit": "s3cr3t"}}},
            "named.b.limit: Input should be a valid integer, unable to parse string as an integer",
            id="a marker's value under a written key of a map",
        ),
        pytest.param(
            {"blocks": [{"title": "a"}, {"title": "a", "command": [_MARKER]}]},
            {"blocks": [{"title": "a"}, {"title": "a", "command": ["s3cr3t"]}]},
            "Value error, duplicate title 'a'",
            id="a rule of a block that holds a marker's value and does not quote it",
        ),
        pytest.param(
            {"blocks": [{"title": _MARKER}, {"title": _MARKER}]},
            {"blocks": [{"title": "s3cr3t"}, {"title": "s3cr3t"}]},
            "the value is refused (value_error)",
            id="a rule that quotes a marker's value",
        ),
        pytest.param(
            {"blocks": [{"title": _MARKER}, {"title": _MARKER}]},
            {"blocks": [{"title": "s3\\cr'3t\n"}, {"title": "s3\\cr'3t\n"}]},
            "the value is refused (value_error)",
            id="a rule that quotes a marker's value escaped",
        ),
        pytest.param(
            {"blocks": [{"title": "a", "host": _MARKER}]},
            {"blocks": [{"title": "a", "host": "{s3cr3t}.x"}]},
            "blocks.0: the value is refused (value_error)",
            id="a rule that quotes a part of a marker's value",
        ),
        pytest.param(
            {"mode": "b", "blocks": [{"title": "a", "host": "{b}.x"}, {"title": "b", "host": _MARKER}]},
            {"mode": "b", "blocks": [{"title": "a", "host": "{b}.x"}, {"title": "b", "host": "{s3cr3t}.x"}]},
            "blocks.0: Value error, no field b; blocks.1: the value is refused (value_error); "
            "mode: Value error, no mode 'b'",
            id="a part of a written value, a part of a marker's and a written value",
        ),
        pytest.param(
            {"blocks": [{"title": "a", "limit": _MARKER, "host": _MARKER}]},
            {"blocks": [{"title": "a", "limit": "1", "host": "{s3cr3t}.x"}]},
            "blocks.0: the value is refused (value_error)",
            id="a rule that quotes a part of a marker's value beside a marker in a number",
        ),
        pytest.param(
            {"blocks": _TWICE, "enabled": _MARKER},
            {"blocks": _TWICE, "enabled": "maybe"},
            "enabled: Input should be a valid boolean, unable to interpret input",
            id="a marker's value a field refuses beside a broken rule",
        ),
        pytest.param(
            {"blocks": _TWICE, "kinds": [{"kind": _MARKER}]},
            {"blocks": _TWICE, "kinds": [{"kind": "x"}]},
            "the value is refused (value_error)",
            id="a rule beside a marker in a required field that is not text",
        ),
        pytest.param(
            {"blocks": _TWICE, "numbers": [_MARKER]},
            {"blocks": _TWICE, "numbers": ["1"]},
            "the value is refused (value_error)",
            id="a rule beside a marker in a list of numbers",
        ),
    ],
)
def test_what_a_marker_gave_is_never_told(written: dict[str, Any], resolved: dict[str, Any], text: str) -> None:
    assert _refused(written, resolved) == text


@pytest.mark.parametrize(
    ("beside", "resolved"),
    [
        pytest.param({"enabled": _MARKER}, {"enabled": "true"}, id="a bool"),
        pytest.param({"level": _MARKER}, {"level": "high"}, id="a literal"),
        pytest.param({"count": _MARKER}, {"count": "7"}, id="a number"),
        pytest.param({"size": _MARKER}, {"size": "any"}, id="a union"),
        pytest.param({"limits": {"x": _MARKER}}, {"limits": {"x": "7"}}, id="a number of a map"),
        pytest.param(
            {"enabled": _MARKER, "named": {"b": {"title": "b", "limit": _MARKER}}},
            {"enabled": "true", "named": {"b": {"title": "b", "limit": "7"}}},
            id="two of them",
        ),
    ],
)
def test_a_rule_keeps_its_words_beside_a_marker_whose_value_its_field_takes(
    beside: dict[str, Any], resolved: dict[str, Any]
) -> None:
    text = _refused({"blocks": _TWICE, **beside}, {"blocks": _TWICE, **resolved})
    assert text == "Value error, duplicate title 'a'"


@pytest.mark.parametrize(
    ("text", "stored", "refusal"),
    [
        pytest.param(
            """
            named:
              b: &base
                title: b
                limit: !ENV ${STORED}
            blocks:
              - <<: *base
                title: a
              - title: a
            """,
            "7",
            "Value error, duplicate title 'a'",
            id="a merged block",
        ),
        pytest.param(
            """
            blocks:
              - &base
                title: a
                limit: !ENV ${STORED}
              - &shared
                <<: *base
                title: b
              - *shared
            """,
            "7",
            "Value error, duplicate title 'b'",
            id="a merged block an alias shares",
        ),
        pytest.param(
            """
            blocks:
              - &base
                title: a
                limit: !ENV ${STORED}
                command:
                  - !ENV ${STORED}
              - <<: *base
            """,
            "7",
            "Value error, duplicate title 'a'",
            id="a list of a merged block",
        ),
        pytest.param(
            """
            blocks:
              - &shared
                title: a
                limit: !ENV ${STORED}
              - *shared
            """,
            "7",
            "Value error, duplicate title 'a'",
            id="a block an alias shares",
        ),
        pytest.param(
            """
            blocks:
              - title: mute
                level: !ENV ${STORED}
            """,
            "low",
            "blocks.0: Value error, no level low",
            id="the default a rule quotes",
        ),
        pytest.param(
            """
            blocks:
              - title: mute
                level: !ENV ${STORED}
            """,
            "high",
            "blocks.0: the value is refused (value_error)",
            id="another value than the default a rule quotes",
        ),
    ],
)
def test_a_rule_beside_a_marker_of_a_loaded_document_is_told_as_the_text_without_it_words_it(
    monkeypatch: pytest.MonkeyPatch, text: str, stored: str, refusal: str
) -> None:
    monkeypatch.setenv("STORED", stored)
    assert _refused(load_manifest(text), parse_manifest_expanded(text)) == refusal


def test_a_path_stops_at_a_map_where_the_refused_value_is_not_given() -> None:
    with pytest.raises(ValidationError) as excinfo:
        _Document.model_validate({"limits": {"x": [1]}})
    assert refusals_text(_Document, excinfo.value) == "limits: Input should be a valid integer"


def test_text_that_reads_like_a_marker_is_refused_in_the_rules_words_where_no_marker_gave_a_value() -> None:
    given = {"mode": "a", "limits": {"x": _MARKER}}
    with pytest.raises(ValidationError) as excinfo:
        _Document.model_validate(given)
    assert refusals_text(_Document, excinfo.value, given=given) == (
        "limits.x: Input should be a valid integer, unable to parse string as an integer"
    )


@pytest.mark.parametrize("module", ["tai42_kit.model_refusals", "tai42_kit.compute"])
def test_a_process_can_import_the_module_first(module: str) -> None:
    ran = subprocess.run([sys.executable, "-c", f"import {module}"], capture_output=True, text=True, check=False)
    assert ran.returncode == 0, ran.stderr


def test_refused_fields_text_tells_the_path_and_the_type_and_no_value() -> None:
    class Limits(BaseModel):
        low: int
        high: int

        @model_validator(mode="after")
        def _ordered(self) -> Limits:
            if self.low > self.high:
                raise ValueError(f"{self.low} is above {self.high}")
            return self

    with pytest.raises(ValidationError) as fields:
        Limits.model_validate({"low": "s3cr3t", "high": "s3cr3t"})
    assert refused_fields_text(fields.value) == "low: int_parsing; high: int_parsing"

    with pytest.raises(ValidationError) as whole:
        Limits.model_validate({"low": 9, "high": 3})
    assert refused_fields_text(whole.value) == "value_error"
