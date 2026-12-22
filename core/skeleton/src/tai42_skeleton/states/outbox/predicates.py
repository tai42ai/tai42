"""The ``state_outbox`` predicates its statements share: which rows order against a save, and when one is due.

A row held for a turn's reply blocks every other turn until the reply lands, but nothing that runs
inside the turn it is held for: that turn's own reply is what releases it. The ``*_for`` predicates
carry that exemption, given the turn the statement runs for as an SQL expression.
"""

from __future__ import annotations

from typing import LiteralString, get_args

from tai42_skeleton.states.context import current_state_context
from tai42_skeleton.states.outbox.models import HeldStatus, RowStatus


def status_in(*statuses: RowStatus) -> LiteralString:
    """``status IN (...)`` over ``statuses``, each a :data:`RowStatus`."""
    return f"status IN ({', '.join(f"'{s}'" for s in statuses)})"


# A row whose records are not yet applied: the FIFO, the record drains, the reads and the
# re-declaration guard order against it.
UNAPPLIED = f"({status_in('awaiting_outcome', 'pending')} OR (status = 'failed' AND records_applied_at IS NULL))"

# A row still outstanding in any phase: the run-entry drains and the calls claim order against it.
OUTSTANDING = status_in("awaiting_outcome", "pending", "calls", "running", "failed")

# A row held for its turn's reply: in flight (``awaiting_outcome``), or ``parked`` while the turn waits
# on a later execution for its reply. A parked row is in neither predicate above: nothing orders
# against it until the resumed turn re-arms it.
HELD = status_in(*get_args(HeldStatus))

# A row whose next attempt may be made now: no backoff is set, or it has ended.
DUE = "(next_attempt_at IS NULL OR next_attempt_at <= clock_timestamp())"


def own_turn() -> str | None:
    """The ambient turn a statement runs for, or ``None`` outside a turn (no row is exempt)."""
    ctx = current_state_context()
    return ctx.turn_id if ctx is not None else None


def not_held_for(turn_sql: LiteralString, alias: LiteralString = "") -> LiteralString:
    """Excludes the rows held in flight for the turn ``turn_sql`` names; a NULL turn excludes nothing."""
    return f"({alias}status <> 'awaiting_outcome' OR {alias}turn_id IS DISTINCT FROM {turn_sql})"


def unapplied_for(turn_sql: LiteralString) -> LiteralString:
    """:data:`UNAPPLIED`, less the rows held in flight for the turn ``turn_sql`` names."""
    return f"{UNAPPLIED} AND {not_held_for(turn_sql)}"


def outstanding_for(turn_sql: LiteralString, alias: LiteralString = "") -> LiteralString:
    """:data:`OUTSTANDING`, less the rows held in flight for the turn ``turn_sql`` names."""
    return f"{alias}{OUTSTANDING} AND {not_held_for(turn_sql, alias)}"
