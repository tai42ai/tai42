"""A pending question's place in the inbox's pending order, and that order's opaque page cursor.

The order is each group's pending-index place (its score, then its id), then the question's place in
the group's stream.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from tai42_contract.interactions import InteractionRequest
from tai42_kit.utils.keyset_paging import decode_cursor, pack_cursor

from tai42_skeleton.utils.sorted_set_keyset import SortedSetPosition

_STREAM_ID = re.compile(r"(\d+)-(\d+)")


def _stream_place(entry_id: str) -> tuple[int, int]:
    match = _STREAM_ID.fullmatch(entry_id)
    if match is None:
        raise ValueError(f"no stream entry id: {entry_id!r}")
    return int(match[1]), int(match[2])


@dataclass(frozen=True, slots=True)
class PendingPosition:
    """A question's place: its group's place in the pending index, then its stream entry id."""

    group: SortedSetPosition
    entry_id: str

    def follows(self, boundary: PendingPosition) -> bool:
        """Whether this place lies past ``boundary`` in the pending order."""
        return self._order_key() > boundary._order_key()

    def _order_key(self) -> tuple[float, str, tuple[int, int]]:
        return self.group.score, self.group.member, _stream_place(self.entry_id)

    def to_token(self) -> str:
        """The place as an opaque page cursor."""
        return pack_cursor(*self.group.to_parts(), self.entry_id)

    @classmethod
    def from_token(cls, token: str) -> PendingPosition:
        """The place a :meth:`to_token` cursor names; :class:`MalformedCursorError` for any other token."""
        return decode_cursor(token, 3, cls._from_parts)

    @classmethod
    def _from_parts(cls, score: str, group_id: str, entry_id: str) -> PendingPosition:
        _stream_place(entry_id)
        return cls(group=SortedSetPosition.from_parts(score, group_id), entry_id=entry_id)


@dataclass(frozen=True, slots=True)
class PendingQuestion:
    """A pending question and its place in the pending order."""

    position: PendingPosition
    request: InteractionRequest
