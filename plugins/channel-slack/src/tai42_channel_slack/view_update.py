"""What an act lays on a view record: the entries its payload carries, the form's update, and its lines. Pure."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from tai42_kit.interactions import hidden_fields, offered_picks

from tai42_channel_slack.correlation import QuestionRecord, ViewLine, ViewRecord
from tai42_channel_slack.form_answer import split_block_id, taken_entries
from tai42_channel_slack.form_blocks import field_instant, form_properties
from tai42_channel_slack.forms import shown_fields, wording_chapter

# Drawn where the caller set no ``form.update_failed`` line.
_UPDATE_FAILED_LINE = "Sorry, this form could not be updated right now. Please try again."


@dataclass(frozen=True)
class Taken:
    """A view with a payload's entries laid on it.

    ``whole`` is whether every entry stands as the person made it: none dropped, no pick cleared.
    """

    view: ViewRecord
    whole: bool


def with_entries(question: QuestionRecord, view: ViewRecord, state_values: Mapping[str, Any], *, paints: int) -> Taken:
    """``view`` with the entries of ``state_values`` made in the blocks it draws now, each pick held to its list.

    ``paints`` is the view's paints at the act's arrival: a line painted by then has been seen and leaves.
    """
    entered = taken_entries(question, view, state_values)
    picks = _filled(offered_picks(_filled(entered), view.options))
    cleared = {name for name, value in _filled(entered).items() if picks.get(name) != value}
    dropped = any(count != view.counts[name] for name, count in map(split_block_id, state_values))
    values = {**{name: value for name, value in view.values.items() if name not in entered}, **picks}
    changed = _changed(question, view.values, values)
    lines = tuple(line for line in view.lines if line.painted is None or line.painted > paints)
    return Taken(
        view=replace(
            view,
            values=values,
            counts=_raised(view.counts, cleared),
            lines=_lines_standing(lines, changed),
        ),
        whole=not (cleared or dropped),
    )


def laid(values: Mapping[str, Any], update: Mapping[str, Any]) -> dict[str, Any]:
    """``values`` under the form's ``update``: a pick its new list does not offer goes, then its values are set.

    A ``None`` value clears its field.
    """
    kept = _filled(offered_picks(values, update.get("options") or {}))
    return {name: value for name, value in {**kept, **(update.get("values") or {})}.items() if value is not None}


def with_update(question: QuestionRecord, view: ViewRecord, update: Mapping[str, Any]) -> ViewRecord:
    """``view`` with the form's ``update`` laid on it, all but its errors.

    A field whose value becomes another is counted, so it is drawn anew. Raises
    :class:`~tai42_channel_slack.form_blocks.FormSchemaError` for a date and time that names no instant.
    """
    values = laid(view.values, update)
    changed = _changed(question, view.values, values)
    return replace(
        view,
        # A value written again keeps the spelling it was held in.
        values={
            **{name: value for name, value in view.values.items() if name not in changed},
            **{name: value for name, value in values.items() if name in changed},
        },
        options={**view.options, **{name: _choices(given) for name, given in (update.get("options") or {}).items()}},
        display={**view.display, **(update.get("display") or {})},
        lines=_lines_standing(view.lines, changed),
        counts=_raised(view.counts, changed),
        form_wrote=view.form_wrote or writes_answer(update),
    )


def writes_answer(update: Mapping[str, Any]) -> bool:
    """Whether the form's ``update`` can change what the person submits."""
    return bool(update.get("values") or update.get("options"))


def with_lines(view: ViewRecord, lines: Sequence[ViewLine]) -> ViewRecord:
    """``view`` with an act's ``lines``, each in the place of an older one under its field."""
    places = {line.field for line in lines}
    return replace(view, lines=(*(line for line in view.lines if line.field not in places), *lines))


def field_line(name: str, text: str) -> ViewLine:
    """``text`` under the field ``name``."""
    return ViewLine(field=name, text=text, about=name, painted=None)


def refusal_line(question: QuestionRecord, view: ViewRecord, name: str | None, text: str) -> ViewLine:
    """Why a submitted answer was refused: under the field ``name`` where ``view`` shows it, else its first field."""
    shown = shown_fields(question, view.values)
    if name in shown:
        return field_line(name, text)
    first = shown[0] if shown else None
    return ViewLine(field=first, text=text, about=first, painted=None)


def failed_line(question: QuestionRecord, *, reason: str = "", about: str | None = None) -> ViewLine:
    """The line over a form that could not be updated: the caller's, with ``reason`` in it, else the platform's.

    ``about`` is the field whose change failed.
    """
    template = wording_chapter(question, "form").get("update_failed")
    text = _UPDATE_FAILED_LINE if template is None else template.replace("{reason}", reason)
    return ViewLine(field=None, text=text, about=about, painted=None)


def answer_of(question: QuestionRecord, view: ViewRecord) -> dict[str, Any]:
    """What the person answers as ``view`` stands: its values without those of the fields these hide."""
    hidden = hidden_fields(form_properties(question.schema), view.values)
    return {name: value for name, value in view.values.items() if name not in hidden}


def _filled(values: Mapping[str, Any]) -> dict[str, Any]:
    return {name: value for name, value in values.items() if not _is_empty(value)}


def _is_empty(value: Any) -> bool:
    return value is None or value == []


def _changed(question: QuestionRecord, before: Mapping[str, Any], after: Mapping[str, Any]) -> set[str]:
    properties = form_properties(question.schema)
    return {
        name for name in {*before, *after} if not _same(name, properties.get(name), before.get(name), after.get(name))
    }


def _same(name: str, spec: Any, one: Any, other: Any) -> bool:
    if _is_empty(one) or _is_empty(other):
        return _is_empty(one) and _is_empty(other)
    if isinstance(spec, dict) and spec.get("format") == "date-time":
        # One moment is written in the person's zone by an entry and in the question's by the form.
        return field_instant(name, one) == field_instant(name, other)
    return one == other


def _raised(counts: Mapping[str, int], names: Collection[str]) -> dict[str, int]:
    return {**counts, **{name: counts[name] + 1 for name in names}}


def _lines_standing(lines: Sequence[ViewLine], changed: Collection[str]) -> tuple[ViewLine, ...]:
    return tuple(line for line in lines if line.about not in changed)


def _choices(given: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    # A blank label or second line is one the choice does not have.
    return [
        {
            "value": choice["value"],
            **{key: choice[key] for key in ("label", "description") if (choice.get(key) or "").strip()},
        }
        for choice in given
    ]
