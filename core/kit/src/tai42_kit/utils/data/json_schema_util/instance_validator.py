"""The validator an instance is checked against a schema with.

Its references resolve inside the schema or into a JSON Schema meta-schema, never by a fetch, and its
decimal steps are judged by decimal text.
"""

from __future__ import annotations

import math
from collections.abc import Iterator
from decimal import Decimal
from functools import cache, lru_cache
from numbers import Rational
from typing import Any, cast

import attrs
import jsonschema
from jsonschema import FormatChecker
from jsonschema.protocols import Validator
from jsonschema.validators import extend
from referencing import Registry

# The registry a validator resolves ``$ref``/``$dynamicRef`` through: it holds no resource and
# retrieves nothing, so a reference resolves only inside the schema itself (``#``, a ``#/…``
# pointer, an anchor, an absolute reference under the root's ``$id``) or into the JSON Schema
# meta-schemas ``jsonschema`` adds to it. A reference naming any other schema does not resolve.
SCHEMA_REFS: Registry[Any] = Registry()


def _ratio(number: Any) -> tuple[int, int]:
    # ``number`` as a whole numerator and denominator, a float by its decimal text: what a person or
    # a JSON document writes.
    if isinstance(number, Rational):
        return int(number.numerator), int(number.denominator)
    return (number if isinstance(number, Decimal) else Decimal(str(number))).as_integer_ratio()


_step_ratio = lru_cache(maxsize=256)(_ratio)


def multiple_of(validator: Validator, step: Any, instance: Any, _schema: Any) -> Iterator[jsonschema.ValidationError]:
    """The ``multipleOf`` keyword of a ``jsonschema`` validator, judged by decimal text in any schema version.

    A number is a multiple of ``0.01`` exactly when its decimal text is, whatever its binary float
    is; a NaN or an infinity is a multiple of nothing.
    """
    if not validator.is_type(instance, "number"):
        return
    if isinstance(instance, int) and isinstance(step, int):
        fits = instance % step == 0
    elif not isinstance(instance, int) and not math.isfinite(instance):
        fits = False
    else:
        (numerator, denominator), (step_numerator, step_denominator) = _ratio(instance), _step_ratio(step)
        fits = numerator * step_denominator % (denominator * step_numerator) == 0
    if not fits:
        yield jsonschema.ValidationError(f"{instance!r} is not a multiple of {step}")


@cache
def _judging_decimals(validator: type[Validator]) -> type[Validator]:
    # ``validator`` whose decimal steps are judged by :func:`multiple_of` (``divisibleBy`` in
    # draft-03), in every subschema.
    steps = {keyword: multiple_of for keyword in ("multipleOf", "divisibleBy") if keyword in validator.VALIDATORS}
    judging = extend(validator, steps)
    held = [(field.name, field.alias) for field in attrs.fields(judging) if field.init]

    def evolve(self: Validator, **changes: Any) -> Validator:
        # ``validator``'s own ``evolve`` picks a subschema's class: this one, or another at a
        # subschema that names a dialect in ``$schema`` and where ``validator`` has a pick of its own.
        picked = validator.evolve(self, **changes)
        if type(picked) is judging:
            return picked
        return _judging_decimals(type(picked))(**{alias: getattr(picked, name) for name, alias in held})

    judging.evolve = evolve
    return judging


def schema_validator[V: Validator = jsonschema.Draft202012Validator](
    schema: Any, validator: type[V] = jsonschema.Draft202012Validator, *, format_checker: FormatChecker | None = None
) -> V:
    """The validator an instance is checked against ``schema`` with, in ``validator``'s schema version.

    References resolve through :data:`SCHEMA_REFS`, and ``multipleOf`` is judged by
    :func:`multiple_of`, also in a subschema whose ``$schema`` names another version. A ``format``
    is judged where ``format_checker`` is given. ``schema`` is not checked here.
    """
    return cast(V, _judging_decimals(validator)(schema, format_checker=format_checker, registry=SCHEMA_REFS))
