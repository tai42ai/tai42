"""The parts the ``state_outbox`` statements share: which rows order against a save, when one is due, a claim's lease.

A row held for a turn's reply blocks every other turn until the reply lands, but nothing that runs
inside the turn it is held for: that turn's own reply is what releases it. The ``*_for`` predicates
carry that exemption, given the turn the statement runs for as an SQL expression.
"""

from __future__ import annotations

from typing import LiteralString, get_args

from psycopg import sql

from tai42_skeleton.states.context import current_state_context
from tai42_skeleton.states.outbox.models import HeldStatus, RowStatus


def status_in(*statuses: RowStatus) -> sql.Composed:
    """``status IN (...)`` over ``statuses``, each a :data:`RowStatus`."""
    return sql.SQL("status IN ({statuses})").format(statuses=sql.SQL(", ").join(map(sql.Literal, statuses)))


# A row whose records are not yet applied: the FIFO, the record drains, the reads and the
# re-declaration guard order against it.
UNAPPLIED = sql.SQL("({waiting} OR (status = 'failed' AND records_applied_at IS NULL))").format(
    waiting=status_in("awaiting_outcome", "pending")
)

# A row still outstanding in any phase: the run-entry drains and the calls claim order against it.
OUTSTANDING = status_in("awaiting_outcome", "pending", "calls", "running", "failed")

# A row held for its turn's reply: in flight (``awaiting_outcome``), or ``parked`` while the turn waits
# on a later execution for its reply. A parked row is in neither predicate above: nothing orders
# against it until the resumed turn re-arms it.
HELD = status_in(*get_args(HeldStatus))

# A row whose next attempt may be made now: no backoff is set, or it has ended.
DUE = sql.SQL("(next_attempt_at IS NULL OR next_attempt_at <= clock_timestamp())")

# A row whose calls a worker may claim: due, or claimed by a worker whose lease lapsed.
CALLS_CLAIMABLE = sql.SQL(
    "(status = 'calls' AND {due}) OR (status = 'running' AND lease_until < clock_timestamp())"
).format(due=DUE)


def lease_ahead(secs_sql: LiteralString) -> sql.Composed:
    """The moment a claim's lease of ``secs_sql`` seconds ends when it is taken or renewed now."""
    return sql.SQL("clock_timestamp() + make_interval(secs => {secs})").format(secs=sql.SQL(secs_sql))


def own_turn() -> str | None:
    """The ambient turn a statement runs for, or ``None`` outside a turn (no row is exempt)."""
    ctx = current_state_context()
    return ctx.turn_id if ctx is not None else None


def not_held_for(turn_sql: LiteralString, alias: LiteralString = "") -> sql.Composed:
    """Excludes the rows held in flight for the turn ``turn_sql`` names; a NULL turn excludes nothing."""
    return sql.SQL("({alias}status <> 'awaiting_outcome' OR {alias}turn_id IS DISTINCT FROM {turn})").format(
        alias=sql.SQL(alias), turn=sql.SQL(turn_sql)
    )


def unapplied_for(turn_sql: LiteralString) -> sql.Composed:
    """:data:`UNAPPLIED`, less the rows held in flight for the turn ``turn_sql`` names."""
    return sql.SQL("{unapplied} AND {not_held}").format(unapplied=UNAPPLIED, not_held=not_held_for(turn_sql))


def pending_save_on(keys_sql: LiteralString, unapplied: sql.Composable) -> sql.Composed:
    """Whether a row ``unapplied`` keeps writes a record of the keys ``keys_sql`` gives."""
    return sql.SQL("EXISTS (SELECT 1 FROM state_outbox WHERE record_keys && {keys} AND {unapplied})").format(
        keys=sql.SQL(keys_sql), unapplied=unapplied
    )


def outstanding_for(turn_sql: LiteralString, alias: LiteralString = "") -> sql.Composed:
    """:data:`OUTSTANDING`, less the rows held in flight for the turn ``turn_sql`` names."""
    return sql.SQL("{alias}{outstanding} AND {not_held}").format(
        alias=sql.SQL(alias), outstanding=OUTSTANDING, not_held=not_held_for(turn_sql, alias)
    )


def outstanding_or_parked_for(turn_sql: LiteralString) -> sql.Composed:
    """The rows :func:`outstanding_for` leaves for the turn ``turn_sql`` names, and every parked one."""
    return sql.SQL("({outstanding} OR {parked})").format(
        outstanding=outstanding_for(turn_sql), parked=status_in("parked")
    )
