"""Validation of a state's record documents against its effective schema.

:func:`validate_document` raises on a record's first misfit, as a write does;
:func:`document_reasons` lists every misfit, as a read-only check does. :class:`RecordValidator`
is the face over them for a caller with no store bound.
"""

from __future__ import annotations

import math
from collections.abc import Iterator
from typing import Any

import jsonschema
from jsonschema import Draft202012Validator
from tai42_contract.states.errors import ValueValidationError
from tai42_contract.states.validation import RecordValidation, ValidationReason

from tai42_kit.states.schema_rules import validate_schema
from tai42_kit.utils.data.json_schema_util import schema_validator

_TOO_DEEP = "it nests too deeply to check against the schema"


def _not_finite(doc: Any) -> Iterator[jsonschema.ValidationError]:
    """A misfit per NaN or infinity in ``doc``: no JSON document holds one, whatever the schema says of its place."""
    pending: list[tuple[Any, Any]] = [(None, doc)]
    while pending:
        place, held = pending.pop()
        entries = held.items() if isinstance(held, dict) else enumerate(held)
        for key, value in entries:
            if isinstance(value, dict | list):
                pending.append(((place, key), value))
            elif isinstance(value, float) and not math.isfinite(value):
                path = [key]
                while place is not None:
                    place, key = place
                    path.append(key)
                yield jsonschema.ValidationError(f"{value} is not a finite number", path=path[::-1])


def validate_document(validator: Draft202012Validator, doc: dict[str, Any], *, where: str | None = None) -> None:
    """Validate the FULL record document with the effective schema's ``validator``.

    The error names the offending JSON path, prefixed with ``where`` (the state and subject a
    batch validation checks) when given. Loud on the first failure, a number that is not finite
    among them; a document that nests too deeply to check is refused at ``$``.
    """
    prefix = "" if where is None else f"{where}: "
    try:
        validator.validate(doc)
        for error in _not_finite(doc):
            raise error
    except jsonschema.ValidationError as exc:
        raise ValueValidationError(
            f"{prefix}record invalid under the state schema at {exc.json_path}: {exc.message}"
        ) from exc
    except RecursionError as exc:
        raise ValueValidationError(f"{prefix}record invalid under the state schema at $: {_TOO_DEEP}") from exc


def document_reasons(validator: Draft202012Validator, doc: dict[str, Any]) -> list[ValidationReason]:
    """EVERY way ``doc`` fails ``validator``'s effective schema, ordered by JSON path.

    The read-only sibling of :func:`validate_document`: where the write path raises on the first
    failure, this collects them all through ``validator.iter_errors``, with every number that is not
    finite, so a caller reports the whole misfit at once. Each reason carries the offending node's
    ``json_path`` and the validator's message; an empty list means the document fits. A document
    that nests too deeply to check has that one reason, at ``$``.
    """
    try:
        errors = [*validator.iter_errors(doc), *_not_finite(doc)]
    except RecursionError:
        return [ValidationReason(path="$", message=_TOO_DEEP)]
    errors.sort(key=lambda error: (error.json_path, error.message))
    return [ValidationReason(path=error.json_path, message=error.message) for error in errors]


class RecordValidator:
    """Validates record documents against one schema, as a write to a declared state would.

    For a caller with no store bound (a test, a check before a deploy): give it the schema a
    record is validated WHOLE against — a declared state's effective schema (the base schema
    with its attachments composed in) — and call :meth:`validate` per document. The schema is
    checked once at construction by the same rules a declaration is
    (:func:`~tai42_kit.states.schema_rules.validate_schema`), and refused loudly with
    :class:`~tai42_contract.states.errors.SchemaValidationError`; the compiled validator is
    then reused for every document. A by-id schema is resolved by the caller first.
    """

    def __init__(self, schema: dict[str, Any]) -> None:
        """Check ``schema`` by the declaration rules, then compile its draft 2020-12 validator once."""
        validate_schema(schema)
        self._validator = schema_validator(schema)

    def validate(self, data: Any) -> RecordValidation:
        """EVERY way ``data`` misfits the schema, ordered by JSON path; ``fits`` when there is none.

        A non-object ``data`` raises :class:`~tai42_contract.states.errors.ValueValidationError`.
        """
        if not isinstance(data, dict):
            raise ValueValidationError("a record document must be a JSON object")
        reasons = document_reasons(self._validator, data)
        return RecordValidation(fits=not reasons, reasons=reasons)


__all__ = ["RecordValidator", "document_reasons", "validate_document"]
