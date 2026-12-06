"""The states' keyset page cursor and a subject's four addressing columns."""

from __future__ import annotations

from tai42_contract.states.errors import ValueValidationError
from tai42_contract.states.models import StateSubject
from tai42_kit.utils.keyset_paging import MalformedCursorError, pack_cursor, unpack_cursor


def _subject_cols(subject: StateSubject) -> tuple[str, str, str, str]:
    """A subject's four addressing columns ``(target_kind, target_name, kind, key)``."""
    return (subject.target_kind, subject.target_name, subject.kind, subject.key)


def _split_cursor(cursor: str) -> tuple[str, str, str, str]:
    """Unpack a ``(target_kind, target_name, subject_kind, subject_key)`` keyset cursor.

    The cursor carries the FULL subject identity, so no two rows sharing a ``(subject_kind,
    subject_key)`` across targets collide at a page boundary. A client-supplied cursor that does not
    carry the four packed parts is a bad input (422), never a 500 from unpacking deep in the query.
    """
    try:
        tk, tn, kind, key = unpack_cursor(cursor, 4)
    except MalformedCursorError:
        raise ValueValidationError("cursor is malformed; use only a cursor returned by a prior page") from None
    return tk, tn, kind, key


def make_cursor(target_kind: str, target_name: str, kind: str, key: str) -> str:
    """Pack a ``(target_kind, target_name, subject_kind, subject_key)`` keyset cursor."""
    return pack_cursor(target_kind, target_name, kind, key)
