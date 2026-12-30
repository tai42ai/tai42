"""What a form's values say once the fields they hide are left out, at any depth."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, NamedTuple

from tai42_kit.interactions.form_fields import holds
from tai42_kit.interactions.form_values import ReadValues
from tai42_kit.interactions.form_vocabulary import hidden_in_group, is_conditional


class _Shown(ReadValues):
    # Reads a form's values without the fields hidden in their group.

    def left_out(self, values: Mapping[str, Any], nodes: list[dict[str, Any]]) -> set[str]:
        return hidden_in_group(nodes, values)


class ShownForm(NamedTuple):
    """The ``values`` a form shows and the names of its own fields it hides, absent ones included."""

    values: dict[str, Any]
    hidden: set[str]


def shown_form(schema: Any, values: Mapping[str, Any]) -> ShownForm:
    """The ``values`` as :func:`shown_values` gives them, and the form's own fields any shape they have hides.

    Raises ``ValueError`` for values nested too deeply to read.
    """
    if not isinstance(schema, dict) or not holds(schema, is_conditional):
        return ShownForm(dict(values), set())
    form = _Shown(schema, is_conditional)
    try:
        shapes = form.reading(values, [schema], []).shapes
        hidden = {name for shape in shapes for name in hidden_in_group(shape.nodes, values)}
        return ShownForm(form.value(values, [schema]), hidden)
    except RecursionError as exc:
        raise ValueError("the form's values nest too deeply to read") from exc


def shown_values(schema: Any, values: Mapping[str, Any]) -> dict[str, Any]:
    """The ``values`` of ``schema``'s fields without those their ``visibleWhen`` hides, at any depth.

    A condition reads the values of its own group as they came
    (:func:`~tai42_kit.interactions.form_vocabulary.hidden_fields`). Where a value may have one of several
    shapes, a field one of them shows stays. Raises ``ValueError`` for values nested too deeply to read.
    """
    return shown_form(schema, values).values
