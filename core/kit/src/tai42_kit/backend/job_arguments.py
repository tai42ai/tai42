"""The JSON data a queued job carries its tool arguments in.

A task branch queues, and a schedule branch or a schedule import stores, the tool's arguments
as JSON data; the worker's ``run_tool`` validates that data against the tool's signature, which turns it back into
each parameter's type. A model, a dataclass, an enum or a datetime travels as its JSON form (a
model's fields under their aliases): a model the host built at run time from a JSON schema names
no importable class, so no queue could rebuild it on the worker.

An argument travels only when its JSON form is JSON data that gives the same value back. One
whose JSON form is not JSON (a NaN or an infinity has no JSON number), loses something (a pydantic
secret dumps as its mask, a ``Field(exclude=True)`` field is dropped, a tuple key turns into a
string) or that has no JSON form at all is refused with :class:`JobArgumentError`, before anything
is queued.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from functools import lru_cache
from typing import Any

from pydantic import PydanticSchemaGenerationError, TypeAdapter, ValidationError
from pydantic_core import PydanticSerializationError, to_jsonable_python

#: The values JSON carries as they are.
_JSON_SCALARS: tuple[type, ...] = (str, int, bool, type(None))


class JobArgumentError(ValueError):
    """A tool argument a job cannot carry: it has no JSON form, or its JSON form gives a different value back."""


def job_arguments(args: Sequence[Any], kwargs: dict[str, Any]) -> tuple[list[Any], dict[str, Any]]:
    """``args`` and ``kwargs`` as the JSON data a job carries; raises :class:`JobArgumentError` naming the argument."""
    return (
        [_job_value(f"args[{index}]", value) for index, value in enumerate(args)],
        {name: _job_value(name, value) for name, value in kwargs.items()},
    )


def _job_value(argument: str, value: Any) -> Any:
    """``value`` as JSON data, refused when that data does not give ``value`` back."""
    try:
        data = to_jsonable_python(value)
    except (PydanticSerializationError, UnicodeDecodeError, TypeError) as exc:
        raise JobArgumentError(f"Job argument {argument!r} has no JSON form: {exc}") from exc
    _require_json(argument, data)
    _require_carried(argument, value, data)
    return data


def _require_json(where: str, data: Any) -> None:
    """Raise unless every number in ``data`` is a JSON number.

    ``to_jsonable_python`` gives objects with string keys, arrays, strings, numbers, booleans and
    null; only a NaN or an infinity among its numbers has no JSON form.
    """
    if isinstance(data, dict):
        for key, item in data.items():
            _require_json(f"{where}[{key!r}]", item)
    elif isinstance(data, list):
        for index, item in enumerate(data):
            _require_json(f"{where}[{index}]", item)
    elif isinstance(data, float) and not math.isfinite(data):
        raise JobArgumentError(f"Job argument {where!r} has no JSON number: {data!r}")


def _require_carried(where: str, value: Any, data: Any) -> None:
    """Raise unless ``data``, validated as ``value``'s own type, gives ``value`` back; containers item by item."""
    if type(value) in _JSON_SCALARS:
        return
    if isinstance(value, dict):
        if len(data) != len(value):
            raise _not_carried(where, value)
        for (key, item), (key_data, item_data) in zip(value.items(), data.items(), strict=True):
            _require_carried(f"{where} key {key!r}", key, key_data)
            _require_carried(f"{where}[{key!r}]", item, item_data)
        return
    if isinstance(value, list | tuple | set | frozenset):
        if not isinstance(data, list) or len(data) != len(value):
            raise _not_carried(where, value)
        for index, (item, item_data) in enumerate(zip(value, data, strict=True)):
            _require_carried(f"{where}[{index}]", item, item_data)
        return
    try:
        rebuilt = _adapter(type(value)).validate_python(data)
    except (ValidationError, PydanticSchemaGenerationError) as exc:
        raise _not_carried(where, value) from exc
    if rebuilt != value:
        raise _not_carried(where, value)


@lru_cache(maxsize=256)
def _adapter(value_type: type) -> TypeAdapter[Any]:
    """The validator of ``value_type``, built once per type."""
    return TypeAdapter(value_type)


def _not_carried(where: str, value: Any) -> JobArgumentError:
    """The refusal of a value at ``where`` whose JSON form does not give it back."""
    return JobArgumentError(
        f"Job argument {where!r} cannot travel as JSON data: its JSON form does not give the same "
        f"{type(value).__name__} back"
    )
