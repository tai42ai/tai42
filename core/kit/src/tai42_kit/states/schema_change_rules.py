"""The rules a change of a state's effective schema meets while the state has records.

A :class:`SchemaChange` is refused when its schema narrows the one the records were stored under
(:meth:`SchemaChange.refuse_lost_fields`), and :func:`refuse_for_record` refuses it for a stored record it
loses a value of (:meth:`SchemaChange.refuse_lost_value`) or that does not fit its schema. The removal of an
attachment by the save that made it (:class:`AttachmentTakenBack`) may remove its fields while no record holds
a value in them. The rules read the schemas and the records they are given; which records a store holds, and
when it judges them, is the store's.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from jsonschema import Draft202012Validator
from tai42_contract.states.errors import SchemaNarrowsError, ValueValidationError

from tai42_kit.states.record_validation import validate_document
from tai42_kit.states.schema_narrowing import narrowing_reasons


@dataclass(frozen=True, slots=True)
class SchemaChange:
    """One change of ``state``'s effective schema, as its door names it.

    ``act`` is what a refusal calls the change ("re-declare", "attach of template 'notes'"). ``template`` and
    ``path`` are the attachment it is of, both ``None`` for a re-declare. ``migratable`` says whether its door
    takes a migration, so a refusal offers one only where it can be given.
    """

    state: str
    effective_schema: dict[str, Any]
    act: str
    template: str | None = None
    path: list[str] | None = None
    migratable: bool = True

    @property
    def extra(self) -> dict[str, Any]:
        """What every refusal of the change carries: the state, and the attachment when it is of one."""
        place = {} if self.template is None else {"template": self.template, "path": self.path}
        return {"state": self.state, **place}

    def refuse_lost_fields(self, stored_schema: dict[str, Any]) -> None:
        """Refuse the change when its schema narrows ``stored_schema``, the one the state's records were stored under.

        Reads the two schemas alone; whether each record fits is judged over the records.
        """
        if reasons := narrowing_reasons(stored_schema, self.effective_schema):
            raise SchemaNarrowsError(
                f"state {self.state!r} has records and the {self.act} narrows its schema ({'; '.join(reasons)}) — "
                f"{'give a migration that rewrites them, or ' if self.migratable else ''}erase the records first",
                extra={**self.extra, "reasons": reasons},
            )

    def refuse_lost_value(self, record: str, document: dict[str, Any]) -> None:
        """Refuse the change when ``document``, stored as ``record``, holds a value the change abandons.

        No value is abandoned by a change :meth:`refuse_lost_fields` admitted.
        """


@dataclass(frozen=True, slots=True)
class AttachmentTakenBack(SchemaChange):
    """The removal of an attachment by the save that made it, which did not complete.

    The fields it removes were declared for that save alone, so they are lost only where a record holds a value at
    the attachment's path: the loss is judged over the records, never over the two schemas.
    """

    def refuse_lost_fields(self, stored_schema: dict[str, Any]) -> None:
        """Admit the removed fields; :meth:`refuse_lost_value` judges what the records hold in them."""

    def refuse_lost_value(self, record: str, document: dict[str, Any]) -> None:
        """Refuse when ``document`` holds a value at the attachment's path."""
        if not holds_value(document, self.path or []):
            return
        reason = f"{record} holds a value at {self.path}"
        raise SchemaNarrowsError(
            f"state {self.state!r} has a record the {self.act} would lose data of: {reason} — detach the template "
            f"with a migration that says what becomes of it",
            extra={**self.extra, "reasons": [reason]},
        )


def record_place(target_kind: str, target_name: str, subject_kind: str, subject_key: str) -> str:
    """A stored record as a refusal names it: its target, then its subject."""
    return f"{target_kind}/{target_name} {subject_kind}/{subject_key}"


def refuse_for_record(
    change: SchemaChange, validator: Draft202012Validator, record: str, document: dict[str, Any]
) -> None:
    """Refuse ``change`` for ``document``, stored as ``record``: a value it loses, or a schema it does not fit.

    ``validator`` is built over the change's effective schema.

    Raises:
        SchemaNarrowsError: ``document`` holds a value the change abandons, or ``validator`` refuses it.
    """
    change.refuse_lost_value(record, document)
    try:
        validate_document(validator, document, where=record)
    except ValueValidationError as exc:
        raise SchemaNarrowsError(
            f"state {change.state!r} has a record the schema of the {change.act} refuses ({exc}) — "
            f"{'give a migration that rewrites the records, or ' if change.migratable else ''}"
            f"erase or correct the record first",
            extra={**change.extra, "reasons": [str(exc)]},
        ) from exc


def holds_value(document: dict[str, Any], path: list[str]) -> bool:
    """Whether ``document`` holds anything, ``null`` included, at ``path``."""
    node: Any = document
    for segment in path:
        if not isinstance(node, dict) or segment not in node:
            return False
        node = node[segment]
    return True
