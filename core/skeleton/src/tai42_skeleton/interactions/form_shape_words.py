"""The labels a refused form field is told with: its own, and that of each row it stands in."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from tai42_kit.interactions.form_values import FormValues

_ROW_LABEL = "Item {n}"


def row_labels(place: Sequence[str | int], wording: Any) -> list[str]:
    """What the rows on the way to ``place`` in a form's answer are called, the outermost first, counted from 1.

    The caller's ``wording.form.fields[<name>].item_label`` names the rows of a list that is the form's own
    field, as the form drawn from it does.
    """
    words = wording
    for key in ("form", "fields", place[0], "item_label"):
        words = words.get(key) if isinstance(words, Mapping) else None
    labels = [(words if step == 1 else None) or _ROW_LABEL for step, held in enumerate(place) if isinstance(held, int)]
    numbers = [held + 1 for held in place if isinstance(held, int)]
    return [label.replace("{n}", str(number)) for label, number in zip(labels, numbers, strict=True)]


def field_label(schema: dict[str, Any], answer: Any, place: Sequence[str | int]) -> str:
    """The ``title`` of the field at ``place`` in a form's ``answer``, else its name."""
    named = [step for step in place if isinstance(step, str)]
    return FormValues(schema, lambda node: "title" in node).label(answer, place) or named[-1]
