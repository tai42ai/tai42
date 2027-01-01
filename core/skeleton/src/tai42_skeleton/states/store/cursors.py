"""The states' keyset page cursors (a subject's identity, a ledger row's id) and a subject's four addressing columns."""

from __future__ import annotations

from typing import Any

from tai42_contract.states.models import StateSubject
from tai42_kit.utils.keyset_paging import decode_cursor, pack_cursor


def _subject_cols(subject: StateSubject) -> tuple[str, str, str, str]:
    """A subject's four addressing columns ``(target_kind, target_name, kind, key)``."""
    return (subject.target_kind, subject.target_name, subject.kind, subject.key)


def subject_fields(row: dict[str, Any]) -> dict[str, Any]:
    """A record row's four addressing columns, under the names a subject has them by."""
    return {
        "target_kind": row["target_kind"],
        "target_name": row["target_name"],
        "kind": row["subject_kind"],
        "key": row["subject_key"],
    }


def row_subject(row: dict[str, Any]) -> StateSubject:
    """The subject a record row's four addressing columns name."""
    return StateSubject(**subject_fields(row))


def _subject_identity(target_kind: str, target_name: str, kind: str, key: str) -> tuple[str, str, str, str]:
    return target_kind, target_name, kind, key


def _split_cursor(cursor: str) -> tuple[str, str, str, str]:
    """Unpack a ``(target_kind, target_name, subject_kind, subject_key)`` keyset cursor.

    The cursor carries the FULL subject identity, so no two rows sharing a ``(subject_kind,
    subject_key)`` across targets collide at a page boundary. A token that does not pack the four
    parts is the codec's :class:`~tai42_kit.utils.keyset_paging.MalformedCursorError`.
    """
    return decode_cursor(cursor, 4, _subject_identity)


def make_cursor(target_kind: str, target_name: str, kind: str, key: str) -> str:
    """Pack a ``(target_kind, target_name, subject_kind, subject_key)`` keyset cursor."""
    return pack_cursor(target_kind, target_name, kind, key)


def _positive_row_id(value: str) -> int:
    row_id = int(value)
    if row_id < 1:
        raise ValueError(f"a row id is a positive integer, got {row_id}")
    return row_id


def make_row_cursor(row_id: int) -> str:
    """Pack the keyset cursor of a page ordered by row id: the page's last row id."""
    return pack_cursor(str(row_id))


def split_row_cursor(cursor: str) -> int:
    """The row id a :func:`make_row_cursor` cursor names; the codec's ``MalformedCursorError`` for any other token."""
    return decode_cursor(cursor, 1, _positive_row_id)
