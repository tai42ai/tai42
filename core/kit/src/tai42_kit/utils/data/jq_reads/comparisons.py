"""The constant-comparison rule: when a jq ``==`` / ``!=`` of a value against a scalar literal decides nothing.

An operand whose every non-``null`` alternative is an array or an object always differs from a scalar literal; an
operand with exactly one non-``null`` alternative, a schema-typed scalar field, always differs from a literal of
another category or outside the field's declared ``enum``. A ``null`` literal is a presence test and decides nothing.
"""

from collections.abc import Callable
from decimal import Decimal
from typing import Any, Final

from tai42_kit.utils.data.jq_reads.facts import ConstantComparison
from tai42_kit.utils.data.jq_reads.paths import read_path
from tai42_kit.utils.data.jq_reads.schema_fields import DECLARED_TYPE_CATEGORY, SCALAR_CATEGORIES, FieldDecl
from tai42_kit.utils.data.jq_reads.syntax import literal_value
from tai42_kit.utils.data.jq_reads.syntax_node import SyntaxNode
from tai42_kit.utils.data.jq_reads.values import Origin, Value, number_equality

__all__ = ["constant_comparison"]

_CONTAINERS: Final = frozenset({"array", "object"})


def constant_comparison(
    operand: Value, other: SyntaxNode, op: str, declaration: Callable[[Origin], FieldDecl | None]
) -> ConstantComparison | None:
    """The comparison ``operand op <other>`` when its result is the same on every run, else ``None``.

    ``declaration`` gives the declared facts of the field a read path reads (``None`` when it is untyped).
    """
    literal = literal_value(other)
    if literal is None or literal.category not in SCALAR_CATEGORIES:
        return None
    alts = [alt for alt in operand if alt.category != "null"]
    if not alts:
        return None
    categories = frozenset(alt.category for alt in alts)
    if categories <= _CONTAINERS:
        origins = {alt.origin for alt in alts}
        origin = next(iter(origins)) if len(origins) == 1 else None
        # The typing declares the program's own input, never a copy an assignment made.
        decl = declaration(origin) if origin and not any(alt.copy for alt in alts) else None
        reported = read_path(origin) if origin is not None else None
        return ConstantComparison(reported, decl, op, literal, "container", categories)
    if len(alts) != 1:
        return None
    (alt,) = alts
    if alt.category not in SCALAR_CATEGORIES or not alt.origin or alt.copy:
        return None
    decl = declaration(alt.origin)
    if decl is None or DECLARED_TYPE_CATEGORY.get(decl.type) != alt.category:
        return None
    if literal.category != alt.category:
        kind = "cross_type"
    elif decl.enum is not None and literal.known and not _enum_contains(decl.enum, literal.value):
        kind = "enum"
    else:
        return None
    return ConstantComparison(read_path(alt.origin), decl, op, literal, kind, categories)


def _enum_contains(enum_values: tuple[Any, ...], value: Any) -> bool:
    """Test jq-semantics membership of ``value`` in ``enum_values``.

    A string equals only an identical string entry, a number an int/float entry unless no jq build takes them as
    equal (:func:`~tai42_kit.utils.data.jq_reads.values.number_equality`; ``2.0 == 2`` holds), and a boolean only the
    same boolean. Python's ``True == 1`` must NOT count — jq ``true == 1`` is false — so bools are compared strictly
    by kind. A non-scalar enum entry (object/array/null) can never equal a scalar literal and is skipped.
    """
    for entry in enum_values:
        if isinstance(value, bool) or isinstance(entry, bool):
            if isinstance(value, bool) and isinstance(entry, bool) and value == entry:
                return True
            continue
        if isinstance(value, Decimal) and isinstance(entry, (int, float)):
            if number_equality(value, Decimal(entry)) is not False:
                return True
            continue
        if isinstance(value, str) and isinstance(entry, str) and value == entry:
            return True
    return False
