"""The ``SecretArgument`` marker: a parameter that takes a platform-marked secret value itself.

``Annotated[T, SecretArgument]`` validates the revealed value against ``T`` and hands the body
the value with its marks still on it, so the body decides where the plain value goes and
every record of the value stays masked. A value without marks is validated and serialized as
``T`` alone, and the JSON schema is ``T``'s. A marked value serializes as itself in python mode
and masked in JSON mode. A refusal of a revealed value (:func:`validate_revealed`) keeps
each error's location and type and never shows the value.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from numbers import Number
from typing import Annotated, Any, LiteralString, cast, get_origin

from pydantic import (
    GetCoreSchemaHandler,
    SerializationInfo,
    SerializerFunctionWrapHandler,
    ValidationError,
    ValidatorFunctionWrapHandler,
)
from pydantic_core import CoreSchema, InitErrorDetails, PydanticCustomError, core_schema
from tai42_contract.secrets import SECRET_PLACEHOLDER, SecretValue, contains_secrets, mask_secrets, unwrap_secrets


def validate_revealed[T](validate: Callable[[Any], T], value: Any) -> T:
    """``validate`` applied to ``value`` with its secrets revealed.

    A ``ValidationError`` is raised again with each error's type and location depth, no input, and
    every secret text in ``value`` masked out of its message, however the message quotes it, and out
    of its location; nothing is chained.
    """
    try:
        return validate(unwrap_secrets(value))
    except ValidationError as exc:
        refusal = _masked_refusal(exc, sorted(_quoted_forms(_secret_texts(value)), key=len, reverse=True))
    raise refusal


def _masked_refusal(exc: ValidationError, secret_texts: list[str]) -> ValidationError:
    line_errors: list[InitErrorDetails] = []
    for error in exc.errors(include_url=False, include_input=False):
        message = error["msg"]
        for text in secret_texts:
            message = message.replace(text, SECRET_PLACEHOLDER)
        # The message rides the context, so a brace inside it is never read as a template field.
        refused = PydanticCustomError(cast(LiteralString, error["type"]), "{message}", {"message": message})
        loc = tuple(SECRET_PLACEHOLDER if part in secret_texts else part for part in error["loc"])
        line_errors.append({"type": refused, "loc": loc, "input": SECRET_PLACEHOLDER})
    return ValidationError.from_exception_data(exc.title, line_errors, hide_input=True)


def _quoted_forms(texts: Iterator[str]) -> set[str]:
    """``texts`` as a message may spell them: as they are, escaped as a Python or JSON literal, and escaped so twice."""
    once = {form for text in texts for form in (text, *_escaped(text))}
    return {form for text in once for form in (text, *_escaped(text))}


def _escaped(text: str) -> Iterator[str]:
    """``text`` inside the quotes of each literal that spells it: ``str``, ``ascii``, ``bytes`` and JSON."""
    yield json.dumps(text)[1:-1]
    yield json.dumps(text, ensure_ascii=False)[1:-1]
    # Beside a double quote a single one is escaped; without one it stands as it is.
    both = "'\""
    for literal in (repr(text + both), ascii(text + both), repr((text + both).encode("utf-8", "surrogatepass"))[1:]):
        escaped = literal[1:-1].removesuffix("\\'\"")
        yield escaped
        yield escaped.replace("\\'", "'")


def _secret_texts(value: Any, *, revealed: bool = False) -> Iterator[str]:
    """The text of every scalar inside each secret of ``value``, as an error message would quote it."""
    if isinstance(value, SecretValue):
        yield from _secret_texts(value.reveal(), revealed=True)
    elif isinstance(value, dict):
        for key, item in value.items():
            if revealed:
                yield from _secret_texts(key, revealed=True)
            yield from _secret_texts(item, revealed=revealed)
    elif isinstance(value, list | tuple):
        for item in value:
            yield from _secret_texts(item, revealed=revealed)
    elif revealed and isinstance(value, str | Number) and not isinstance(value, bool) and (text := str(value)):
        yield text


def _validate_revealed(value: Any, handler: ValidatorFunctionWrapHandler) -> Any:
    if not contains_secrets(value):
        return handler(value)
    validate_revealed(handler, value)
    return value


def _serialize_marked(value: Any, handler: SerializerFunctionWrapHandler, info: SerializationInfo) -> Any:
    if not contains_secrets(value):
        return handler(value)
    return mask_secrets(value) if info.mode_is_json() else value


class _SecretArgumentMarker:
    """The single ``SecretArgument`` instance's pydantic behaviour."""

    def __get_pydantic_core_schema__(self, source: Any, handler: GetCoreSchemaHandler) -> CoreSchema:
        schema = handler(source)
        return core_schema.no_info_wrap_validator_function(
            _validate_revealed,
            schema,
            serialization=core_schema.wrap_serializer_function_ser_schema(
                _serialize_marked, schema=schema, info_arg=True
            ),
        )

    def __repr__(self) -> str:
        return "SecretArgument"


SecretArgument = _SecretArgumentMarker()


def accepts_secrets(annotation: Any) -> bool:
    """Whether ``annotation`` is ``Annotated[..., SecretArgument, ...]``."""
    return get_origin(annotation) is Annotated and any(meta is SecretArgument for meta in annotation.__metadata__)
