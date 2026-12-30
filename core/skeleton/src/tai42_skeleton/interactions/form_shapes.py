"""The one form-shape check: every FORM field whose value breaks its declared shape, and its words.

:func:`form_shape_errors` (the ``tai42_app.interactions.form_shape_errors`` facet) judges a form's
values against the SAME effective schema the answer door applies — per-send option lists stamped,
reaction-fed choices typed only, fields hidden by their ``visibleWhen`` dropped — plus the platform
date constraints, and returns one :class:`~tai42_contract.interactions.FormShapeError` per failing
field: a typed kind, the bound it names and the platform's plain sentence
(:func:`~tai42_skeleton.interactions.form_shape_words.shape_sentence`, the one table of the
platform's words for a broken shape). Every surface calls it inside the form
before the submit leaves it, and the answer door refuses a FORM answer with its first error, so the
door and every in-form check have one owner of the rules and of the words.

The typed string formats are asserted by :data:`FORM_FORMAT_CHECKER`. python-jsonschema treats
``format`` as a bare annotation unless a ``FormatChecker`` carrying a checker for it is passed, and
its default set needs packages the skeleton does not declare, so the checker carries exactly the
form formats: each value's shape is the platform's one regex (:data:`FORMAT_PATTERNS`, shared with
every surface's client-side check) and a ``date``/``time``/``date-time`` must also name a real
calendar value (by the stdlib). Every other format stays an annotation.
"""

from __future__ import annotations

import datetime
import itertools
import re
from collections.abc import Collection, Mapping, Sequence
from typing import Any, NamedTuple, cast

import jsonschema
from tai42_contract.interactions import AnswerFormat, FormShapeError, FormShapeKind, QuestionFormat
from tai42_contract.interactions.models.form_choices import named_choices
from tai42_kit.interactions import options_with_times_written, with_times_written
from tai42_kit.interactions.form_fields import FormFields, own_fields
from tai42_kit.interactions.form_shown import shown_form
from tai42_kit.interactions.form_vocabulary import FORMAT_PATTERNS

from tai42_skeleton.interactions.form_answer_rules import (
    date_refusals,
    effective_answer_schema,
    is_choice_list_fault,
    is_replaced_choice_fault,
    required_names,
    send_options,
)
from tai42_skeleton.interactions.form_left_empty import Told, asked_faults, filled, told_fault
from tai42_skeleton.interactions.form_schema import check_form_schema_rules, form_schema_validator
from tai42_skeleton.interactions.form_shape_words import shape_sentence
from tai42_skeleton.interactions.moving_dates import with_dates_written
from tai42_skeleton.interactions.schema_rules import answer_validator

_FORMAT_RES = {name: re.compile(pattern) for name, pattern in FORMAT_PATTERNS.items()}


def _shape_matches(form_format: str, value: str) -> bool:
    return _FORMAT_RES[form_format].fullmatch(value) is not None


def _is_date(value: object) -> bool:
    """A ``date`` value is ``YYYY-MM-DD`` (zero-padded) naming a real calendar date."""
    if not isinstance(value, str):
        return True
    if not _shape_matches("date", value):
        return False
    try:
        datetime.date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _is_time(value: object) -> bool:
    """A ``time`` value is ``HH:MM`` or ``HH:MM:SS`` naming a real wall-clock time, its hour of two digits."""
    if not isinstance(value, str):
        return True
    if not _shape_matches("time", value):
        return False
    try:
        datetime.time.fromisoformat(value)
    except ValueError:
        return False
    return True


def _is_date_time(value: object) -> bool:
    """A ``date-time`` value is an RFC 3339 timestamp with a mandatory ``Z``/``±HH:MM`` offset."""
    if not isinstance(value, str):
        return True
    if not _shape_matches("date-time", value):
        return False
    try:
        # RFC 3339 permits a lowercase ``t``/``z``; the only letters a matched value can carry
        # are those two designators, so upper-casing lets ``fromisoformat`` (which wants the
        # canonical forms) validate the calendar without loosening the shape the regex fixed.
        datetime.datetime.fromisoformat(value.upper())
    except ValueError:
        return False
    return True


def _is_email(value: object) -> bool:
    """An ``email`` value is one ``@`` between a non-empty local part and a dotted domain, no whitespace."""
    if not isinstance(value, str):
        return True
    return _shape_matches("email", value)


#: The format checker every answer check passes to jsonschema: exactly the form string formats.
FORM_FORMAT_CHECKER = jsonschema.FormatChecker(formats=())
FORM_FORMAT_CHECKER.checks("date")(_is_date)
FORM_FORMAT_CHECKER.checks("time")(_is_time)
FORM_FORMAT_CHECKER.checks("date-time")(_is_date_time)
FORM_FORMAT_CHECKER.checks("email")(_is_email)


# A jsonschema keyword -> the kind it breaks and the ``params`` key its bound rides under.
_KEYWORD_KINDS: dict[str, tuple[FormShapeKind, str]] = {
    "type": (FormShapeKind.TYPE, "type"),
    "pattern": (FormShapeKind.PATTERN, "pattern"),
    "format": (FormShapeKind.FORMAT, "format"),
    "minLength": (FormShapeKind.MIN_LENGTH, "minLength"),
    "maxLength": (FormShapeKind.MAX_LENGTH, "maxLength"),
    "minimum": (FormShapeKind.MINIMUM, "minimum"),
    "maximum": (FormShapeKind.MAXIMUM, "maximum"),
    "minItems": (FormShapeKind.MIN_ITEMS, "minItems"),
    "maxItems": (FormShapeKind.MAX_ITEMS, "maxItems"),
}


def _error(field: str, kind: FormShapeKind, params: dict[str, Any]) -> FormShapeError:
    return FormShapeError(field=field, kind=kind, params=params, message=shape_sentence(kind, params))


def _keyword_error(field: str, error: jsonschema.ValidationError) -> FormShapeError:
    # The shape error for one jsonschema fault located on ``field`` (or inside it).
    if is_choice_list_fault(error):
        return _error(field, FormShapeKind.ENUM, {})
    keyword = str(error.validator)
    if keyword == "required":
        # The field missing is one inside ``field``, which is not itself the one left out.
        sentence = shape_sentence(FormShapeKind.REQUIRED, {})
        return _error(field, FormShapeKind.OTHER, {"keyword": keyword}).model_copy(update={"message": sentence})
    mapped = _KEYWORD_KINDS.get(keyword)
    if mapped is None:
        return _error(field, FormShapeKind.OTHER, {"keyword": keyword})
    kind, param = mapped
    return _error(field, kind, {param: error.validator_value})


class FormShapeScan:
    """One pass of the form-shape check: the answer read, its per-field errors and the faults no form field owns.

    ``answer`` is what the values answer: without the fields hidden by their ``visibleWhen``, at any
    depth, and the required ones left empty, its times written.
    ``errors`` is one :class:`FormShapeError` per failing field in schema order, then one per missing
    required name the form declares no property for; ``unowned_faults``
    the jsonschema faults no declared property owns — one located on the answer object itself (an
    unknown property under ``additionalProperties: false``, a root-level keyword) or under an answer
    key the schema governs only through ``additionalProperties``/``patternProperties``. The answer
    door refuses those too. ``first`` is where in the answer what the first of the ``errors`` refuses stands.
    """

    def __init__(
        self,
        answer: dict[str, Any],
        errors: list[FormShapeError],
        unowned_faults: list[jsonschema.ValidationError],
        *,
        first: tuple[str | int, ...] = (),
    ) -> None:
        """Hold the ``answer``, the per-field ``errors``, the ``unowned_faults`` and the ``first`` error's place."""
        self.first = first
        self.answer = answer
        self.errors = errors
        self.unowned_faults = unowned_faults


def _form_schema(question: QuestionFormat) -> tuple[dict[str, Any], dict[str, Any]]:
    # The question's payload and its object schema, their dates and times written; a non-FORM question
    # or a missing schema is a caller bug.
    if question.answer_format is not AnswerFormat.FORM:
        raise ValueError(f"form_shape_errors needs a FORM question, got {question.answer_format.value}")
    payload = question.format_payload or {}
    schema = payload.get("schema")
    if not isinstance(schema, dict):
        raise ValueError("form_shape_errors needs a FORM question carrying an object schema")  # noqa: TRY004 raised type is intentional (invariant/state/validation taxonomy); TypeError would change behaviour
    data = payload.get("data")
    if isinstance(data, dict) and (options := send_options(data)):
        written = options_with_times_written(schema, options, question.time_zone)
        payload = {**payload, "data": {**data, "options": written}}
    return payload, with_dates_written(schema, question.time_zone)


def _reaction_choices(payload: dict[str, Any]) -> list[str]:
    # The fields whose choice list a reaction feeds.
    reactions = payload.get("reactions")
    return reactions.get("choices", []) if isinstance(reactions, dict) else []


def _sent_lists(payload: dict[str, Any], schema: dict[str, Any], name: str) -> list[set[str]]:
    # Every list the picks of the field ``name`` are held to: the send's own, else each its schema states,
    # by reference or joined to it included. Empty for a field held to none.
    if own := send_options(payload.get("data")).get(name):
        return [{option["value"] for option in own}]
    fields = FormFields(schema)
    field = fields.parts(fields.within(fields.parts([schema], chosen=False), name), chosen=False)
    picks = fields.parts(fields.within(field, 0), chosen=False) or field
    named = [[choice.value for choice in named_choices(node) or []] for node in picks]
    return [{str(value) for value in listed} for listed in [*(node.get("enum") for node in picks), *named] if listed]


def unsent_choices(
    question: QuestionFormat, options: Mapping[str, Sequence[Mapping[str, Any]]]
) -> dict[str, list[str]]:
    """The values the choice lists ``options`` add to those the form was sent with, by field.

    A field the form's ``reactions.choices`` names takes any list, and one sent with no list is held to none:
    neither is told. The times of ``options`` are written.
    """
    payload, schema = _form_schema(question)
    fed = _reaction_choices(payload)
    unsent: dict[str, list[str]] = {}
    for name in (name for name in options if name not in fed):
        lists = _sent_lists(payload, schema, name)
        listed = [choice["value"] for choice in options[name]]
        if new := [value for value in listed if any(value not in sent for sent in lists)]:
            unsent[name] = new
    return unsent


class _Placed(NamedTuple):
    # A field's shape error and where in the answer what it refuses stands.
    error: FormShapeError
    place: tuple[str | int, ...]


def _in_earlier_row(place: tuple[str | int, ...], other: tuple[str | int, ...]) -> bool:
    # Whether ``place`` stands in a row of the answer before the one ``other`` stands in.
    apart = next(((step, than) for step, than in zip(place, other, strict=False) if step != than), None)
    return apart is not None and isinstance(apart[0], int) and isinstance(apart[1], int) and apart[0] < apart[1]


def _first_fault_per_field(
    faults: list[jsonschema.ValidationError],
    declared: Collection[str],
    in_scope: list[str],
    schema: dict[str, Any],
    *,
    prefill: bool = False,
) -> tuple[dict[str, _Placed], list[jsonschema.ValidationError]]:
    # Each in-scope field's FIRST jsonschema fault, that of its earliest row, as its shape error,
    # and the faults no declared property owns (on the answer object itself, or under an undeclared
    # answer key). A declared field outside ``in_scope`` is another step's, so its faults are that
    # step's to report.
    first: dict[str, _Placed] = {}
    unowned: list[jsonschema.ValidationError] = []
    for fault in faults:
        path = list(fault.absolute_path)
        field = str(path[0]) if path else None
        if field is None or field not in declared:
            unowned.append(fault)
        elif field in in_scope and (field not in first or _in_earlier_row(tuple(path), first[field].place)):
            in_list = is_choice_list_fault(fault)
            told = Told(fault, tuple(path)) if in_list else told_fault(fault, schema, prefill=prefill)
            first[field] = _Placed(_keyword_error(field, told.fault), told.place)
    return first, unowned


class _JudgedValues(NamedTuple):
    # What a form's values answer: the ``given`` ones, the names of the demanded ones ``left`` empty, and
    # every fault of the given ones.
    given: dict[str, Any]
    left: set[str]
    faults: list[jsonschema.ValidationError]


def _judge(
    payload: dict[str, Any],
    schema: dict[str, Any],
    values: Mapping[str, Any],
    sent: Mapping[str, Any],
    *,
    prefill: bool = False,
) -> _JudgedValues:
    # ``values`` against the send's effective schema, judged by the version the schema names: once without
    # the fields nothing is filled in, for what is missing, and once as they came. The root ``required``
    # is the caller's, so the schema walked carries none. The conditions read what was ``sent``. Of a
    # ``prefill``, what a hidden field holds is judged too.
    data = payload.get("data")
    choices = _reaction_choices(payload)
    effective = effective_answer_schema(schema, data, choices)
    walked = {key: value for key, value in effective.items() if key != "required"}
    try:
        # The same rules check the form ask ran on the schema, so a schema asked is a schema checked.
        check_form_schema_rules(walked)
    except ValueError as exc:
        raise ValueError(f"question schema is invalid: {exc}") from exc

    def judge(answer: Any) -> list[jsonschema.ValidationError]:
        validator = answer_validator(walked, form_schema_validator(walked), format_checker=FORM_FORMAT_CHECKER)
        faults = asked_faults(validator.iter_errors(answer), answer, walked, prefill=prefill)
        return [fault for fault in faults if not is_replaced_choice_fault(fault, data, choices)]

    def place(fault: jsonschema.ValidationError) -> tuple[tuple[str | int, ...], tuple[str | int, ...]]:
        return tuple(fault.absolute_path), tuple(fault.absolute_schema_path)

    try:
        given, came = filled(values, walked, sent)
        missing, own = judge(given), judge(came)
    except RecursionError as exc:
        raise ValueError("answer nests too deeply to check") from exc
    demanded = set(required_names(schema, own_fields(schema)))
    for fault in missing:
        if fault.absolute_path:
            # A field not given has one fault: draft-03's ``required``, which stands on the property.
            demanded.add(str(fault.absolute_path[0]))
        elif fault.validator == "required":
            demanded.update(name for name in cast("list[str]", fault.validator_value) if name not in given)
    left = (values.keys() - given.keys()) & demanded
    seen = {place(fault) for fault in missing}
    faults = [*missing, *(fault for fault in own if place(fault) not in seen)]
    return _JudgedValues(
        {name: value for name, value in values.items() if name not in left},
        left,
        [fault for fault in faults if not (fault.absolute_path and str(fault.absolute_path[0]) in left)],
    )


def scan_form_shapes(
    question: QuestionFormat,
    values: Mapping[str, Any],
    *,
    fields: Collection[str] | None = None,
    partial: bool = False,
) -> FormShapeScan:
    """Run the form-shape check once and return the answer, its per-field errors and its field-less faults.

    See :func:`form_shape_errors` for the arguments. A ``visibleWhen`` reads the ``values`` as they came,
    their times written (:func:`~tai42_kit.interactions.with_times_written`); the required fields left empty
    (:func:`~tai42_skeleton.interactions.form_left_empty.filled`) leave after that. A schema
    jsonschema cannot use (a malformed stored schema) or an answer nested past the recursion limit raises
    ``ValueError``.
    """
    payload, schema = _form_schema(question)
    properties = own_fields(schema)
    written = with_times_written(schema, values, question.time_zone)
    shown, not_shown = shown_form(schema, written)
    hidden = (not_shown - written.keys()) | (written.keys() - shown.keys())
    given, left, faults = _judge(payload, schema, {k: v for k, v in written.items() if k not in hidden}, written)
    # What a group hides is not judged, and leaves the answer once the rest of it was.
    visible = {name: shown[name] for name in given}
    demanded = [] if partial else list(dict.fromkeys([*required_names(schema, properties), *sorted(left)]))
    in_scope = [str(name) for name in properties if fields is None or name in fields]
    first, unowned = _first_fault_per_field(faults, [str(name) for name in properties], in_scope, schema)
    for place, kind, params in date_refusals(schema, visible, came=written):
        field = str(place[0])
        if field in in_scope and (field not in first or _in_earlier_row(place, first[field].place)):
            first[field] = _Placed(_error(field, kind, params), place)
    errors: list[_Placed] = []
    for name in in_scope:
        if name in visible:
            if name in first:
                errors.append(first[name])
        # The one fault an absent field has is draft-03's ``required``, which stands on the property.
        elif name not in hidden and not partial and (name in demanded or name in first):
            errors.append(_Placed(_error(name, FormShapeKind.REQUIRED, {}), (name,)))
    if fields is None:
        errors.extend(
            _Placed(_error(name, FormShapeKind.REQUIRED, {}), (name,))
            for name in demanded
            if name not in properties and name not in visible
        )
    return FormShapeScan(visible, [each.error for each in errors], unowned, first=errors[0].place if errors else ())


def form_shape_errors(
    question: QuestionFormat,
    values: Mapping[str, Any],
    *,
    fields: Collection[str] | None = None,
    partial: bool = False,
) -> list[FormShapeError]:
    """Every FORM field whose value in ``values`` breaks its declared shape, one error per field.

    ``question`` is a FORM :class:`~tai42_contract.interactions.QuestionFormat`. The values are
    judged against the answer door's own effective schema (per-send option lists, reaction-fed
    choices typed only, fields hidden by their ``visibleWhen`` — evaluated on ``values`` — neither
    demanded nor checked) and then the platform date constraints; each failing field yields its
    FIRST broken shape in schema order. A required field left empty is judged as
    one left out (:func:`~tai42_skeleton.interactions.form_left_empty.filled`), any other by its
    value. ``fields`` restricts the check to the named top-level
    properties (a step of a stepped form; a range END on it still reads its START from ``values``);
    ``partial=True`` demands nothing (no ``required`` error) — absent fields are never checked. A
    required name the form declares no property for is demanded last, by a whole check alone.
    Pure — no store read. Raises ``ValueError`` for a non-FORM question, a question with no object
    schema, or a schema jsonschema cannot use.
    """
    return scan_form_shapes(question, values, fields=fields, partial=partial).errors


def _hangs_on_a_condition(fault: jsonschema.ValidationError) -> bool:
    # Whether ``fault`` comes from the ``then``/``else`` of an ``if`` over the whole answer, not from a rule
    # inside the field's own property.
    above = itertools.takewhile(lambda keyword: keyword != "properties", fault.absolute_schema_path)
    return any(keyword in ("then", "else") for keyword in above)


def prefilled_shape_errors(question: QuestionFormat) -> list[FormShapeError]:
    """Every field a form is sent prefilled with a value its answer would be refused for, one error per field.

    ``question`` is a FORM question whose payload carries the send's ``data``. Its values are judged as
    :func:`form_shape_errors` judges an answer, for every prefilled field, one now hidden by its
    ``visibleWhen`` included. The fields left unfilled are not judged: none is demanded, and a rule that
    holds under an ``if`` over the whole answer waits for them.
    """
    payload, schema = _form_schema(question)
    sent = payload["data"]["values"]
    values, _, judged = _judge(payload, schema, sent, sent, prefill=True)
    faults = [fault for fault in judged if not _hangs_on_a_condition(fault)]
    prefilled = list(values)
    first, _ = _first_fault_per_field(faults, prefilled, prefilled, schema, prefill=True)
    for place, kind, params in date_refusals(schema, values):
        field = str(place[0])
        if field not in first or _in_earlier_row(place, first[field].place):
            first[field] = _Placed(_error(field, kind, params), place)
    return [each.error for each in first.values()]
