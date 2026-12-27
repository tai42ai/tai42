"""Data shapes for the runs index.

The run kinds and the terminal outcome vocabulary, the persisted row, and the read filter. The
store compares ``principal``, ``key``, ``session_id`` and the preset by equality and interprets
nothing else of a row.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from tai42_kit.utils.keyset_paging import decode_cursor, pack_cursor

# The closed outcome vocabulary the ``run_index_outcome_check`` constraint enforces:
# ``running`` is the dispatch-start state (``ended_at`` still NULL); ``success`` /
# ``error`` are the normal terminal states; ``parked`` is a dispatch that ended on a park
# signal — a ``SuspendedInteraction`` (its tool async-parked), a ``ResumeBuffered`` (a
# resume that answered one ask and left its siblings open; the run stays parked), or a
# ``ResumeHandedOff`` (a resume whose run's end is another's to deliver) — or a
# resume a live drive of the same step turned away (its answer is kept; that drive or a later
# attempt brings the run's end) — a terminal record for THIS dispatch even though the
# deferred answers are delivered out of band, so recording ``success`` over the unfinished
# work would be a lie (mirrors the tool-run surface's ``parked``);
# ``aborted`` is a run whose dispatch was CANCELLED (``asyncio.CancelledError`` — a
# user abort, a shutdown drain, an epoch retire) — cancelled is not failed, so it is
# never conflated with ``error``; one its turn budget cancelled is an ``error``.
RunOutcome = Literal["running", "success", "error", "parked", "aborted"]

# The run kinds a row records: an outermost tool dispatch's declared kind (``tool`` or
# ``model-call``) or a session turn (``turn``); the ``run_index_kind_check`` constraint enforces it.
RunKind = Literal["tool", "model-call", "turn"]


@dataclass(frozen=True)
class RunRow:
    """One persisted runs-index row, as the store reads it back.

    ``kind`` is the run kind, ``door`` the door the run entered through, ``principal`` the account
    it acted as (``None`` for the platform's own runs under the system door) and ``key`` the minted
    key it acted as (``None`` on an account-bound run). ``tool_name`` is the tool a dispatch's run
    dispatched (``None`` on a turn row). ``preset_name``/``preset_version`` are set for a dispatch
    of a registered preset. ``session_id`` and ``turn`` name a turn row's session and turn.
    ``trace_id`` is the monitoring trace for deep-linking — NULLABLE and best-effort.
    ``interaction_id`` is the first question the row carries, kept from then on: the interaction id a
    dispatch parked on, or the one a resume dispatch answers. A run resumed from one question and
    stopped on another stays under the first, so the second question's id finds only the rows of its
    own answer. ``error`` is the
    failure's text on a run whose ``outcome`` is ``error`` (``None`` on every other), each character
    the row cannot hold replaced by U+FFFD. ``ended_at`` is ``None`` while the run is still ``running``.
    ``cost_usd``, ``input_tokens`` and ``output_tokens`` are the figures the run reported (``None``:
    none reported); ``attempts`` each attempt's outcome; ``calls`` one entry per nested call the run
    made, flat at every depth, in the order they ended: an entry's cost holds the cost of the calls
    inside it, so the entries' costs are never summed; ``connections`` the connections the run used;
    ``resumed_interactions`` the parked interaction ids this run resumed or took across its dispatch
    span. Timestamps are ISO-8601 strings.
    """

    run_id: str
    kind: RunKind
    door: str
    principal: str | None
    key: str | None
    tool_name: str | None
    preset_name: str | None
    preset_version: int | None
    trace_id: str | None
    session_id: str | None
    turn: int | None
    interaction_id: str | None
    outcome: RunOutcome
    error: str | None
    started_at: str
    ended_at: str | None
    cost_usd: float | None
    input_tokens: int | None
    output_tokens: int | None
    attempts: list[dict[str, Any]]
    calls: list[dict[str, Any]]
    connections: list[dict[str, Any]]
    resumed_interactions: list[str]
    order_key: str


@dataclass(frozen=True)
class RunScope:
    """Whose rows a list statement reads.

    ``every_row``: every row (access control off, or the platform-internal principal). Else a
    restricted caller (``key`` set) reads the rows whose ``key`` it is, and nothing else; an
    unrestricted caller reads the rows whose ``principal`` it is and the rows of the presets
    named in ``presets``.
    """

    every_row: bool = False
    principal: str | None = None
    key: str | None = None
    presets: tuple[str, ...] = ()


@dataclass(frozen=True)
class RunIndexFilter:
    """The read filter the list door passes the store — every field optional.

    An unset field is not filtered on. ``preset`` / ``version`` / ``principal`` / ``session`` /
    ``interaction`` are equality matches (``interaction`` selects the rows whose first question it
    is: a run resumed from one question and stopped on another is found under the first alone);
    ``outcome`` is one of :data:`RunOutcome`, ``running`` selecting the in-flight and
    crash-interrupted runs; ``t0`` / ``t1`` are an inclusive ``started_at`` range. ``principal``,
    ``session`` and ``interaction`` match only the rows whose ``principal`` the reader is: a row read
    as its facts only shows none of them.
    """

    preset: str | None = None
    version: int | None = None
    principal: str | None = None
    session: str | None = None
    interaction: str | None = None
    outcome: RunOutcome | None = None
    t0: datetime | None = None
    t1: datetime | None = None


@dataclass(frozen=True)
class ScopedRunRow:
    """A row the list statement read, and whether the reader reads it whole.

    ``whole`` is false for a row the reader reads only through its preset: it sees the row's facts.
    """

    row: RunRow
    whole: bool


@dataclass(frozen=True)
class RunIndexCursor:
    """The position a list page continues after: the last row's ``(started_at, order_key)``."""

    started_at: datetime
    order_key: str

    def to_token(self) -> str:
        """The opaque cursor token a page answers as its ``next_cursor``."""
        return pack_cursor(self.started_at.isoformat(), self.order_key)

    @classmethod
    def from_token(cls, token: str) -> RunIndexCursor:
        """The position ``token`` names; :class:`MalformedCursorError` for a token no page answered."""
        return decode_cursor(token, 2, cls._from_parts)

    @classmethod
    def _from_parts(cls, started_at: str, order_key: str) -> RunIndexCursor:
        instant = datetime.fromisoformat(started_at)
        uuid.UUID(order_key)
        if instant.tzinfo is None:
            raise ValueError(f"the run index's started_at is an aware instant, got {started_at!r}")
        return cls(started_at=instant, order_key=order_key)


@dataclass(frozen=True)
class RunIndexPage:
    """One page of the list: its rows, and the cursor of the next page (``None``: no row lies past it)."""

    rows: list[ScopedRunRow]
    next: RunIndexCursor | None
