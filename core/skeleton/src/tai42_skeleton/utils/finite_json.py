"""JSON rendering that refuses a non-finite float.

JSON has no form for NaN or an infinity, and pydantic's JSON rendering turns one into ``null`` (a
model's default config included), so a value's python-mode rendering is read for one first and the
value refused: a raised :class:`NonFiniteNumberError`, never a silent ``null``.
"""

from __future__ import annotations

import math

from pydantic import BaseModel


class NonFiniteNumberError(ValueError):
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


def finite_model_json(model: BaseModel, subject: str) -> str:
    """``model`` as JSON; a non-finite float in it raises :class:`NonFiniteNumberError` naming ``subject``."""
    refuse_non_finite_floats(model.model_dump(), subject)
    return model.model_dump_json()
