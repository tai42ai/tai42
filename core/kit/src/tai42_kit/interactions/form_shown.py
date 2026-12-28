"""What a form's values say once the fields they hide are left out, at any depth."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from tai42_kit.interactions.form_fields import fields_of, holds
from tai42_kit.interactions.form_values import ReadValues
from tai42_kit.interactions.form_vocabulary import hidden_fields


def _is_conditional(node: dict[str, Any]) -> bool:
    return "visibleWhen" in node


class _Shown(ReadValues):
    # Reads a form's values without the fields hidden in their group.

    def left_out(self, values: Mapping[str, Any], nodes: list[dict[str, Any]]) -> set[str]:
        return {name for node in nodes for name in hidden_fields(fields_of(node), values)}


def shown_values(schema: Any, values: Mapping[str, Any]) -> dict[str, Any]:
    """The ``values`` of ``schema``'s fields without those their ``visibleWhen`` hides, at any depth.

    A condition reads the values of its own group as they came
    (:func:`~tai42_kit.interactions.form_vocabulary.hidden_fields`). Where a value may have one of several
    shapes, a field one of them shows stays. Raises ``ValueError`` for values nested too deeply to read.
    """
    if not isinstance(schema, dict) or not holds(schema, _is_conditional):
        return dict(values)
    try:
        return _Shown(schema, _is_conditional).value(values, [schema])
    except RecursionError as exc:
        raise ValueError("the form's values nest too deeply to read") from exc
