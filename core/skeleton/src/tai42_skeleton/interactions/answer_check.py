"""The one check of an answer against its question's format.

``check_answer(question, answer)`` validates an answer against a
:class:`~tai42_contract.interactions.QuestionFormat` (the answer format plus its payload),
raising :class:`~tai42_contract.interactions.AnswerMismatchError` on a mismatch, or where the
answer holds a character no store keeps, and returning the answer the consumer receives when it
conforms. ``read_reply_text(question, reply)`` reads a person's typed reply as the answer it gives,
by that same check.
"""

from __future__ import annotations

import functools
import json
import math
from collections.abc import Callable, Iterator, Mapping
from typing import Any

import attrs
import jsonschema
from jsonschema.exceptions import best_match
from jsonschema.protocols import Validator
from jsonschema.validators import extend, validator_for
from tai42_contract.interactions import AnswerFormat, AnswerMismatchError, FormShapeError, QuestionFormat, shape_reply
from tai42_kit.utils.error_text import REFUSED_CHARACTER, failure_text

from tai42_skeleton.conversations.drawn_replies import DrawnReplies, built_in_text
from tai42_skeleton.interactions.form_shape_words import field_label
from tai42_skeleton.interactions.form_shapes import FORM_FORMAT_CHECKER, scan_form_shapes
from tai42_skeleton.interactions.schema_rules import answer_validator

#: The head every schema refusal of the check opens with.
_SCHEMA_MISMATCH_HEAD = "answer does not match schema"


def _schema_error_field(exc: Exception) -> str | None:
    """The failing ANSWER field's dotted path for a field-located ``jsonschema.ValidationError``, or ``None``.

    The path is like ``count`` or ``a.b``; ``None`` when the fault has no answer-field location.
    Only ``jsonschema.ValidationError`` locates a fault in the answer: its ``.json_path``
    (``$``-rooted, e.g. ``$.count``) names the field. ``SchemaError`` also carries a
    ``.json_path``, but it points INTO the stored schema (e.g. ``properties.x.type``) — a
    location no answering human owns — so it is never surfaced; a malformed schema, a root-level
    ValidationError with ``json_path == "$"``, and ``RecursionError`` all yield ``None``.
    """
    json_path = exc.json_path if isinstance(exc, jsonschema.ValidationError) else None
    if isinstance(json_path, str) and json_path not in ("", "$"):
        # Drop the ``$`` root and a leading ``.`` so a top-level field reads as
        # ``count`` rather than ``$.count``; a nested path keeps its dotted shape.
        # A key's lone surrogate has no UTF-8, so a refusal naming it as it is could not be sent.
        return failure_text(json_path[1:].removeprefix("."))
    return None


def _schema_error_words(exc: Exception) -> str:
    """The check's words for a schema fault, with no head and no field."""
    return getattr(exc, "message", None) or str(exc)


def _schema_error_message(exc: Exception) -> str:
    """The mismatch message for a schema failure, naming the failing ANSWER field when the error locates one.

    Uses ``_schema_error_field`` so a human on any surface can tell WHICH field failed; a
    pathless fault falls back to the bare message.
    """
    message = _schema_error_words(exc)
    field = _schema_error_field(exc)
    if field is not None:
        return f"{_SCHEMA_MISMATCH_HEAD} at {field}: {message}"
    return f"{_SCHEMA_MISMATCH_HEAD}: {message}"


class _KeyFault(jsonschema.ValidationError):
    """A fault the check found in a key of the answer (``propertyNames``), never in a part of it."""


@functools.cache
def _naming_key_faults(validator: type[Validator]) -> type[Validator]:
    """``validator`` whose ``propertyNames`` faults are :class:`_KeyFault` in any subschema, the check's words kept."""
    keywords: dict[str, Callable[..., Iterator[_KeyFault]]] = {}
    judge_keys = validator.VALIDATORS.get("propertyNames")
    if judge_keys is not None:

        def property_names(checker: Validator, names: Any, instance: Any, schema: Any) -> Iterator[_KeyFault]:
            for fault in judge_keys(checker, names, instance, schema):
                yield _KeyFault.create_from(fault)

        keywords["propertyNames"] = property_names
    naming = extend(validator, keywords)

    def evolve(self: Validator, **changes: Any) -> Validator:
        # A subschema naming ``$schema`` is judged by the class that dialect names, as jsonschema's
        # own ``evolve`` picks it, and that class names key faults too.
        schema = changes.setdefault("schema", self.schema)
        for field in attrs.fields(type(self)):
            if field.init:
                changes.setdefault(field.alias, getattr(self, field.name))
        return _naming_key_faults(validator_for(schema, default=validator))(**changes)

    naming.evolve = evolve
    return naming


def _judges_a_key(exc: jsonschema.ValidationError) -> bool:
    """Whether ``exc`` is a fault in a key of the answer: a :class:`_KeyFault` or a fault within one."""
    fault: object = exc
    while isinstance(fault, jsonschema.ValidationError):
        if isinstance(fault, _KeyFault):
            return True
        fault = fault.parent
    return False


def _schema_fault(answer: Any, schema: dict) -> Exception | None:
    """One run of the check of ``answer`` against ``schema``: the fault it finds, or ``None`` where it conforms."""
    try:
        # ``jsonschema.validate``'s own steps (the class the schema's ``$schema`` names, its
        # meta-check, the best-matching fault), with references resolved through
        # ``SCHEMA_REFS``, which fetches no schema.
        validator = validator_for(schema, default=jsonschema.Draft202012Validator)
        validator.check_schema(schema)
        checker = answer_validator(schema, _naming_key_faults(validator), format_checker=FORM_FORMAT_CHECKER)
        return best_match(checker.iter_errors(answer))
    except (jsonschema.SchemaError, RecursionError) as exc:
        # A malformed schema, and a recursive schema or deeply-nested answer blowing up the
        # validator, are faults of the untrusted input; any other exception is a server bug.
        return exc


class AnswerRefusedError(AnswerMismatchError):
    """An answer refused with the reply ``code``, its text filled from ``tokens``; the message is the built-in text."""

    def __init__(self, code: str, tokens: Mapping[str, str | float] | None = None, *, field: str | None = None) -> None:
        """Build the error of the reply ``code``, naming the answer's own ``field`` where one is refused."""
        self.code = code
        self.tokens = {} if tokens is None else dict(tokens)
        super().__init__(built_in_text(code, **self.tokens), field=field)


class FormFieldRefusedError(AnswerRefusedError):
    """A form's field refused by its shape: ``field`` is the form's own field that is or holds it.

    ``place`` is where in the ``answer`` what is refused stands.
    """

    def __init__(self, error: FormShapeError, *, place: tuple[str | int, ...], answer: dict[str, Any]) -> None:
        """Build the refusal of the shape ``error``, whose value stands at the ``place`` of the ``answer``."""
        reply = shape_reply(error.kind, error.params)
        super().__init__(reply.code, reply.tokens, field=error.field)
        self.place = place
        self.answer = answer


def _schema_refusal(detail: str, *, field: str | None = None) -> AnswerRefusedError:
    """The refusal whose words the check of a schema wrote itself."""
    return AnswerRefusedError("answer_schema", {"detail": detail}, field=field)


async def refusal_text(refused: AnswerMismatchError, replies: DrawnReplies) -> str:
    """Why an answer was refused, as the person of the ``replies`` reads it."""
    if isinstance(refused, AnswerRefusedError):
        return await replies.text(refused.code, **refused.tokens)
    return str(refused)


def refused_fields_text(errors: Mapping[str, Any], schema: dict[str, Any], answer: Any) -> str:
    """Why a form's own check refused it: the check's sentence of each field, led by the field's label."""
    return "; ".join(f"{field_label(schema, answer, (name,))}: {sentence}" for name, sentence in errors.items())


def schema_mismatch(answer: Any, schema: dict) -> tuple[str, str | None] | None:
    """Validate ``answer`` against ``schema``; return ``(message, field)`` on a validation failure, else ``None``.

    ``message`` is the mismatch text, ``field`` the failing answer field's dotted path (``None``
    for a root-level or otherwise non-locatable fault). Returns ``None`` when the answer conforms.
    """
    fault = _schema_fault(answer, schema)
    if fault is None:
        return None
    return _schema_error_message(fault), _schema_error_field(fault)


#: What a person's wording of a fault names in place of the part of their reply the check judged.
_REPLY_NOUN = "the reply"


def _parts_of(value: Any) -> Iterator[tuple[tuple[str | int, ...], Any]]:
    """Every part of ``value`` — itself, then each member and item, depth first — with its path."""
    pending: list[tuple[tuple[str | int, ...], Any]] = [((), value)]
    while pending:
        path, part = pending.pop()
        yield path, part
        if isinstance(part, dict):
            pending.extend(((*path, key), member) for key, member in reversed(part.items()))
        elif isinstance(part, list):
            pending.extend(((*path, index), part[index]) for index in reversed(range(len(part))))


def _judged_part_paths(exc: jsonschema.ValidationError, answer: Any) -> list[tuple[str | int, ...]]:
    """The paths in ``answer`` of the part ``exc`` judged; none where it judged a key.

    The fault's own path where the part there is the judged instance; else every part that is it,
    since a ``false`` schema's fault carries no path — more than one where the parts share one
    object (a small number, a short string, ``true``, ``null``).
    """
    if _judges_a_key(exc):
        return []
    part = answer
    for step in exc.absolute_path:
        part = part[step]
    if part is exc.instance:
        return [tuple(exc.absolute_path)]
    return [path for path, found in _parts_of(answer) if found is exc.instance]


def _without_echo(message: str, echo: str) -> str:
    """``message`` with ``echo``, the judged part's ``repr``, put as the noun where it stands as a whole word.

    jsonschema writes a judged instance into its words as a whole ``repr``: at their opening, else
    once further on (a ``false`` schema's words end with it). Where the words open with it, a later
    equal word is the schema's (a bound), so the opening alone is replaced.
    """
    if message.startswith(f"{echo} "):
        return f"{_REPLY_NOUN}{message.removeprefix(echo)}"
    start = message.rfind(f" {echo}")
    end = start + 1 + len(echo)
    if start == -1 or (end < len(message) and message[end] != " "):
        return message
    return f"{message[: start + 1]}{_REPLY_NOUN}{message[end:]}"


def _person_reason(exc: Exception, answer: Any) -> str:
    """The check's words for ``exc`` worded for the person who gave ``answer``, the reply never repeated.

    No head; ``at <field>: `` where the fault has a field; and the noun in the place of the judged
    part of the reply.
    """
    message = _schema_error_words(exc)
    located = exc
    if isinstance(exc, jsonschema.ValidationError):
        paths = _judged_part_paths(exc, answer)
        if paths:
            message = _without_echo(message, repr(exc.instance))
        if len(paths) == 1:
            located = jsonschema.ValidationError(message, path=paths[0])
    field = _schema_error_field(located)
    return f"at {field}: {message}" if field is not None else message


def schema_mismatch_reason(answer: Any, schema: dict) -> str | None:
    """Validate ``answer`` against ``schema``; return the fault worded for a person, else ``None``."""
    fault = _schema_fault(answer, schema)
    return None if fault is None else _person_reason(fault, answer)


def _check_text(_question: QuestionFormat, answer: Any) -> Any:
    """A TEXT answer must be a string."""
    if not isinstance(answer, str):
        raise AnswerRefusedError("answer_not_text")
    return answer


def _check_confirm(_question: QuestionFormat, answer: Any) -> Any:
    """A CONFIRM answer must be a boolean."""
    if not isinstance(answer, bool):
        raise AnswerRefusedError("answer_not_yes_or_no")
    return answer


def _check_select(question: QuestionFormat, answer: Any) -> Any:
    """A SELECT answer must be one of the question's offered options."""
    options = (question.format_payload or {}).get("options", [])
    if answer not in options:
        raise AnswerRefusedError("answer_not_offered", {"options": str(options)})
    return answer


def _check_form(question: QuestionFormat, answer: Any) -> Any:
    """Validate a FORM answer through the one form-shape check; RETURN the answer the consumer receives.

    The returned object is the submitted answer with every field HIDDEN by its
    ``visibleWhen`` predicate (evaluated on the submitted values) REMOVED — the documented
    meaning of a conditional field: a hidden field is not required, not validated, and a
    value sent for it is dropped rather than faulted. A time of a one-digit hour is returned with
    two. The shapes (the effective schema with per-send option lists and reaction-fed choices typed
    only, then the date constraints) are judged by
    :func:`~tai42_skeleton.interactions.form_shapes.scan_form_shapes`: the first failing field is
    refused with the reply its broken shape reads as and its name;
    a fault no declared field owns (on the answer object itself, or under a key only
    ``additionalProperties``/``patternProperties`` govern) is refused with the schema's message and
    its location.
    """
    if not isinstance(answer, dict):
        raise AnswerRefusedError("answer_not_object")
    payload = question.format_payload or {}
    schema = payload.get("schema")
    if not isinstance(schema, dict):
        raise _schema_refusal("question schema is invalid: missing or non-object schema")
    try:
        scan = scan_form_shapes(question, answer)
    except ValueError as exc:
        raise _schema_refusal(str(exc)) from exc
    if scan.errors:
        raise FormFieldRefusedError(scan.errors[0], place=scan.first, answer=scan.answer)
    if scan.unowned_faults:
        fault = scan.unowned_faults[0]
        raise _schema_refusal(_schema_error_message(fault), field=_schema_error_field(fault))
    return scan.answer


def _check_schema_only(question: QuestionFormat, answer: Any) -> Any:
    """A FREE or EXTERNAL answer is any JSON value, checked ONLY against a given ``schema``.

    Verbatim when the question declared no schema; otherwise the answer must conform to it.
    """
    schema = (question.format_payload or {}).get("schema")
    if schema is None:
        return answer
    mismatch = schema_mismatch(answer, schema)
    if mismatch is not None:
        message, field = mismatch
        raise _schema_refusal(message, field=field)
    return answer


# Per-format answer checks, keyed by ``AnswerFormat`` — one contract each. Each RETURNS the
# answer the consumer receives (unchanged for every format but FORM, which drops the fields
# hidden by their conditional predicate).
_ANSWER_CHECKS: dict[AnswerFormat, Callable[[QuestionFormat, Any], Any]] = {
    AnswerFormat.TEXT: _check_text,
    AnswerFormat.CONFIRM: _check_confirm,
    AnswerFormat.SELECT: _check_select,
    AnswerFormat.FORM: _check_form,
    AnswerFormat.FREE: _check_schema_only,
    AnswerFormat.EXTERNAL: _check_schema_only,
}


def _refuse_unstorable_characters(answer: Any) -> None:
    """Raise ``AnswerMismatchError`` where a text or a key of ``answer`` holds a character no store keeps.

    The error's field is the text's, or that of the object holding the key.
    """
    for path, part in _parts_of(answer):
        texts = part if isinstance(part, dict) else (part,)
        for text in texts:
            found = REFUSED_CHARACTER.search(text) if isinstance(text, str) else None
            if found is not None:
                character = f"U+{ord(found[0]):04X}"
                field = _schema_error_field(jsonschema.ValidationError(character, path=path))
                raise AnswerRefusedError("answer_unstorable_character", {"character": character}, field=field)


def check_answer(question: QuestionFormat, answer: Any) -> Any:
    """Validate ``answer`` against ``question``; raise ``AnswerMismatchError`` on a mismatch.

    An answer that fits and holds a character no store keeps is refused the same way.

    RETURNS the answer the consumer receives when it conforms — identical to the input for
    every format but FORM, which returns the answer with conditionally-hidden fields removed
    (the one place this cross-cutting rule lives, so every answer door records the same
    effective answer). An answer format with no check registered is a server bug, never a
    client error.
    """
    check = _ANSWER_CHECKS.get(question.answer_format)
    if check is None:
        raise RuntimeError(f"unhandled answer_format: {question.answer_format}")
    effective = check(question, answer)
    _refuse_unstorable_characters(effective)
    return effective


#: Each reading a person's reply is read in, by the name its reason is led by.
_TEXT_READING = "as text"
_VALUE_READING = "as a value"


def _parse_reply(reply: str) -> tuple[bool, Any]:
    """``(True, value)`` for a reply that is a JSON value, ``(False, None)`` otherwise.

    A non-finite number (``NaN``, ``Infinity``, a literal past a float's range) is no JSON value an
    answer can hold; a value nested past the decoder's depth does not parse.
    """
    try:
        return True, json.loads(reply, parse_constant=_refuse_json_constant, parse_float=_finite_float)
    except (ValueError, RecursionError):
        return False, None


def _refuse_json_constant(constant: str) -> Any:
    raise ValueError(f"{constant} is no JSON value")


def _finite_float(literal: str) -> float:
    value = float(literal)
    if not math.isfinite(value):
        raise ValueError(f"{literal} is past a float's range")
    return value


def _read_free_reply(question: QuestionFormat, reply: str) -> Any:
    """A ``free`` ask's reply: the text the check admits, else the JSON value it admits, else a refusal."""
    schema = (question.format_payload or {}).get("schema")
    if schema is None:
        parses, value = _parse_reply(reply)
        return value if parses else reply
    text_reason = schema_mismatch_reason(reply, schema)
    if text_reason is None:
        return reply
    parses, value = _parse_reply(reply)
    reasons = [f"{_TEXT_READING}, {text_reason}"]
    if parses:
        value_reason = schema_mismatch_reason(value, schema)
        if value_reason is None:
            return value
        reasons.append(f"{_VALUE_READING}, {value_reason}")
    raise _schema_refusal(f"{_SCHEMA_MISMATCH_HEAD}: {'; '.join(reasons)}")


def read_reply_text(question: QuestionFormat, reply: Any) -> Any:
    """A person's typed ``reply`` to ``question`` read as the answer it gives; ``AnswerMismatchError`` on a refusal.

    A ``text`` ask's reply is the text as given and a ``free`` ask's is read by the ask's own
    check; every other format takes a value, never a typed reply. The answer returned is then
    checked as every answer is.
    """
    if question.answer_format not in (AnswerFormat.TEXT, AnswerFormat.FREE):
        fmt = question.answer_format.value
        article = "an" if fmt[0] in "aeiou" else "a"
        raise AnswerMismatchError(f"{article} {fmt} ask takes answer, not answer_text")
    reply = _check_text(question, reply)
    if question.answer_format is AnswerFormat.TEXT:
        return reply
    return _read_free_reply(question, reply)
