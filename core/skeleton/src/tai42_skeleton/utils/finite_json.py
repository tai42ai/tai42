"""JSON rendering that refuses a value a store could not hold or read back.

JSON has no form for NaN or an infinity, and pydantic's JSON rendering turns one into ``null`` (a
model's default config included), so a value's python-mode rendering is read for one first and the
value refused: a raised :class:`NonFiniteNumberError`, never a silent ``null``. That rendering also goes deeper
than pydantic's own JSON reading, so a model a store reads back so is written by :func:`readable_model_json`.
"""

from __future__ import annotations

import json
import math
from typing import TYPE_CHECKING

from pydantic import BaseModel
from pydantic_core import from_json

if TYPE_CHECKING:
    from collections.abc import Collection


class UnstorableJsonError(ValueError):
    """A value has no JSON a store can hold and read back."""


class NonFiniteNumberError(UnstorableJsonError):
    """A value to render as JSON holds a NaN or an infinity, which JSON cannot carry."""


def refuse_non_finite_floats(rendered: object, subject: str) -> None:
    """Raise :class:`NonFiniteNumberError` naming ``subject`` where ``rendered`` holds a non-finite float.

    ``rendered`` is a python-mode rendering: plain containers and scalars.
    """
    pending = [rendered]
    while pending:
        value = pending.pop()
        if isinstance(value, float):
            if not math.isfinite(value):
                raise NonFiniteNumberError(f"{subject} holds a number JSON cannot carry ({value})")
        elif isinstance(value, dict):
            pending.extend(value.values())
        elif isinstance(value, list | tuple | set | frozenset):
            pending.extend(value)


def finite_model_json(model: BaseModel, subject: str, *, exclude: Collection[str] = ()) -> str:
    """``model`` less its ``exclude`` fields as JSON; a non-finite float in it raises :class:`NonFiniteNumberError`.

    The error names ``subject``.
    """
    omitted = set(exclude)
    refuse_non_finite_floats(model.model_dump(exclude=omitted), subject)
    return model.model_dump_json(exclude=omitted)


def readable_model_json(model: BaseModel, subject: str) -> str:
    """``model`` as JSON a store reads back; :class:`UnstorableJsonError` naming ``subject`` where it cannot.

    A non-finite float in it raises that error's own :class:`NonFiniteNumberError`.
    """
    try:
        stored = finite_model_json(model, subject)
        from_json(stored)
    except UnstorableJsonError:
        raise
    except ValueError as exc:
        raise UnstorableJsonError(f"{subject} cannot be stored and read back: {exc}") from exc
    return stored


def finite_json(value: object, subject: str) -> str:
    """``value`` as JSON; a value with none raises :class:`UnstorableJsonError` naming ``subject``.

    A non-finite float raises that error's own :class:`NonFiniteNumberError`. The encoder runs first: it refuses
    a value that holds itself, over which the search for a non-finite float would not end.
    """
    try:
        rendered = json.dumps(value)
    except (TypeError, ValueError, RecursionError) as exc:
        raise UnstorableJsonError(f"{subject} has no JSON: {exc}") from exc
    refuse_non_finite_floats(value, subject)
    return rendered
