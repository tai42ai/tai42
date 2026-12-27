"""A parameter annotated ``Annotated[T, SecretArgument]`` takes a platform-marked secret value itself.

The declared type validates the revealed value, so a wrong type is refused as it would be
without the marker, and the value the body receives keeps its marks. A value without marks
is validated exactly as the plain type validates it, and the JSON schema is the plain type's.
A refusal of a marked value keeps each error's location and type and never shows the value.
"""

from __future__ import annotations

import json
import re
import warnings
from collections.abc import Callable
from typing import Annotated, Any

import pytest
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, TypeAdapter, ValidationError
from tai42_contract.secrets import SecretValue

from tai42_kit.utils.data import SecretArgument, accepts_secrets, validate_revealed


def test_a_marked_value_is_validated_revealed_and_returned_marked() -> None:
    secret = SecretValue("s")

    assert TypeAdapter(Annotated[str, SecretArgument]).validate_python(secret) is secret


def test_a_marked_value_of_the_wrong_type_is_refused() -> None:
    with pytest.raises(ValidationError) as excinfo:
        TypeAdapter(Annotated[int, SecretArgument]).validate_python(SecretValue("not-a-number"))

    assert excinfo.value.errors()[0]["type"] == "int_parsing"


def test_a_value_without_marks_is_validated_as_the_plain_type() -> None:
    adapter = TypeAdapter(Annotated[int, SecretArgument])

    assert adapter.validate_python("5") == 5
    with pytest.raises(ValidationError) as excinfo:
        TypeAdapter(Annotated[str, SecretArgument]).validate_python(5)
    assert excinfo.value.errors()[0]["type"] == "string_type"


def test_marks_inside_a_container_stay_on_the_returned_value() -> None:
    secret = SecretValue("s")

    validated = TypeAdapter(Annotated[list[str], SecretArgument]).validate_python([secret, "plain"])

    assert validated == [secret, "plain"]
    assert validated[0] is secret


@pytest.mark.parametrize(
    ("marked", "plain"),
    [
        (Annotated[str, SecretArgument], str),
        (Annotated[int, SecretArgument], int),
        (Annotated[list[str], SecretArgument], list[str]),
        (Annotated[dict[str, Any], SecretArgument], dict[str, Any]),
    ],
)
def test_the_json_schema_is_the_plain_types(marked: Any, plain: Any) -> None:
    assert TypeAdapter(marked).json_schema() == TypeAdapter(plain).json_schema()


def test_accepts_secrets_reads_the_marker_off_an_annotation() -> None:
    assert accepts_secrets(Annotated[str, SecretArgument])
    assert accepts_secrets(Annotated[list[int], "doc", SecretArgument])
    assert not accepts_secrets(str)
    assert not accepts_secrets(Annotated[str, "doc"])


def test_a_marked_value_dumps_as_itself_and_masked_in_json_mode() -> None:
    adapter = TypeAdapter(Annotated[list[str], SecretArgument])
    value = adapter.validate_python(["a", SecretValue("s")])

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert adapter.dump_python(value) == value
        assert adapter.dump_python(value, mode="json") == ["a", "[secret]"]
        assert adapter.dump_python(["a", "b"], mode="json") == ["a", "b"]


def _shown(exc: ValidationError) -> str:
    return f"{exc!s} {exc!r} {exc.errors()} {exc.json()} {exc.__context__!r} {exc.__cause__!r}"


@pytest.mark.parametrize(
    ("marked", "plain", "error_type"),
    [
        pytest.param(dict[str, Annotated[int, SecretArgument]], "plain-secret-text", "int_parsing", id="declared-type"),
        pytest.param(
            dict[str, Annotated[str, Field(max_length=3), SecretArgument]],
            "plain-secret-text",
            "string_too_long",
            id="constraint",
        ),
        pytest.param(dict[str, Annotated[int, SecretArgument]], "brace{0}secret", "int_parsing", id="braces"),
    ],
)
def test_a_marked_value_is_refused_without_its_value(marked: Any, plain: str, error_type: str) -> None:
    adapter: TypeAdapter[dict[str, Any]] = TypeAdapter(marked)

    with pytest.raises(ValidationError) as excinfo:
        adapter.validate_python({"token": SecretValue(plain)})

    assert [(error["type"], error["loc"]) for error in excinfo.value.errors()] == [(error_type, ("token",))]
    assert plain not in _shown(excinfo.value)


def _quoting(value: str) -> str:
    raise ValueError(f"cannot use {value}")


def test_validate_revealed_masks_a_secret_quoted_in_an_error_message() -> None:
    adapter = TypeAdapter(dict[str, Annotated[str, AfterValidator(_quoting)]])

    with pytest.raises(ValidationError) as excinfo:
        validate_revealed(adapter.validate_python, {"a": SecretValue("quoted-secret"), "b": "pl{0}ain"})

    errors = excinfo.value.errors()
    assert [(error["type"], error["loc"]) for error in errors] == [("value_error", ("a",)), ("value_error", ("b",))]
    assert errors[1]["msg"] == "Value error, cannot use pl{0}ain"
    assert "quoted-secret" not in _shown(excinfo.value)


class _Closed(BaseModel):
    model_config = ConfigDict(extra="forbid")

    n: int = 0


@pytest.mark.parametrize(
    ("annotation", "error_type"),
    [
        pytest.param(dict[str, dict[str, int]], "int_parsing", id="value-under-a-secret-key"),
        pytest.param(dict[str, _Closed], "extra_forbidden", id="secret-key-a-closed-model-refuses"),
    ],
)
def test_validate_revealed_masks_a_secret_key_in_the_error_location(annotation: Any, error_type: str) -> None:
    adapter = TypeAdapter(annotation)

    with pytest.raises(ValidationError) as excinfo:
        validate_revealed(adapter.validate_python, {"p": SecretValue({"sk-LIVE-KEY": "x"})})

    errors = excinfo.value.errors()
    assert [(error["type"], error["loc"]) for error in errors] == [(error_type, ("p", "[secret]"))]
    assert "sk-LIVE-KEY" not in _shown(excinfo.value)


_ESCAPED = 'line one\nit\'s "q" C:\\new\u00e9\U0001f511 end'


@pytest.mark.parametrize(
    "quote",
    [
        pytest.param(str, id="itself"),
        pytest.param(repr, id="repr"),
        pytest.param(ascii, id="ascii"),
        pytest.param(json.dumps, id="json"),
        pytest.param(lambda value: json.dumps(value, ensure_ascii=False), id="json-text"),
        pytest.param(lambda value: repr({"k": [value]}), id="repr-of-a-container"),
        pytest.param(lambda value: repr(json.dumps({"k": value})), id="escaped-twice"),
        pytest.param(lambda value: repr(value.encode()), id="bytes"),
    ],
)
@pytest.mark.parametrize("secret", [_ESCAPED, "it's\n", "a\\b", "x\ty\rz\x00\u2028"])
def test_validate_revealed_masks_a_secret_in_every_form_a_message_quotes_it(
    secret: str, quote: Callable[[str], str]
) -> None:
    def refuse(value: str) -> str:
        raise ValueError(f"cannot use <{quote(value)}> here")

    adapter = TypeAdapter(Annotated[str, AfterValidator(refuse)])
    with pytest.raises(ValidationError) as excinfo:
        validate_revealed(adapter.validate_python, SecretValue(secret))

    shown = re.fullmatch(r"Value error, cannot use <(.*)> here", excinfo.value.errors()[0]["msg"], re.DOTALL)
    assert shown is not None
    # Only the marks around the secret, and the container's own ``k`` or ``b``, stand beside the placeholder.
    assert re.sub(r"[^A-Za-z0-9]", "", shown[1]) in {"secret", "ksecret", "bsecret"}
