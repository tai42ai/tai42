"""The retention sweep — op-ledger and expired-record pruning.

Plus the reads of the op-ledger and default record retention windows from the state-store settings.
"""

from __future__ import annotations

from psycopg import sql
from psycopg.rows import dict_row
from tai42_contract.states.errors import StatesError
from tai42_contract.states.models import MAX_RETENTION_DAYS

from tai42_skeleton.states.db import states_settings
from tai42_skeleton.states.outbox.predicates import UNAPPLIED

from .connection import _pool, _settings


class _RetentionStore:
    """The op-ledger and expired-record pruning.

    A window subtracted from now can fall before the earliest timestamp the database holds, so a
    record's AGE is compared with its window, and the ledger's window reaches back to the epoch at most.
    """

    async def prune_ops(self, retention_days: int) -> int:
        """Delete op-ledger rows older than ``retention_days`` and return how many were removed."""
        async with (
            _pool(_settings()) as pool,
            pool.connection() as conn,
            conn.cursor() as cur,
        ):
            await cur.execute(
                "DELETE FROM state_applied_ops "
                "WHERE applied_at < now() - least(make_interval(days => %s), now() - to_timestamp(0))",
                (retention_days,),
            )
            return cur.rowcount

    async def prune_expired(self, default_retention_days: int | None) -> dict[str, int]:
        """Delete every record past its state's EFFECTIVE retention, in ONE atomic statement.

        Effective retention is the state's own ``retention_days`` when set, else
        the global default; ``NULL`` keeps records forever. A record that a save with unapplied
        records writes is kept. Returns ``{state: rows_deleted}``.
        """
        async with (
            _pool(_settings()) as pool,
            pool.connection() as conn,
            conn.cursor(row_factory=dict_row) as cur,
        ):
            await cur.execute(
                sql.SQL(
                    "DELETE FROM state_records r USING state_declarations d WHERE r.state = d.name "
                    "AND COALESCE(d.retention_days, %(default)s) IS NOT NULL "
                    "AND now() - r.updated_at > make_interval(days => COALESCE(d.retention_days, %(default)s)) "
                    "AND NOT EXISTS (SELECT 1 FROM state_outbox CROSS JOIN LATERAL unnest(record_keys) AS written "
                    "WHERE {unapplied} AND written::jsonb = jsonb_build_array("
                    "r.state, r.target_kind, r.target_name, r.subject_kind, r.subject_key)) "
                    "RETURNING r.state"
                ).format(unapplied=UNAPPLIED),
                {"default": default_retention_days},
            )
            counts: dict[str, int] = {}
            for row in await cur.fetchall():
                counts[row["state"]] = counts.get(row["state"], 0) + 1
            return counts


def store_settings_retention() -> int:
    """The op-ledger retention window in days from the current state-store settings, validated LOUDLY.

    A ``0``/negative value would turn the retention sweep's op-ledger prune into a full
    ledger wipe, so a misconfigured value refuses the sweep instead.
    """
    value = states_settings().op_retention_days
    if isinstance(value, bool) or not isinstance(value, int) or value < 1 or value > MAX_RETENTION_DAYS:
        raise StatesError(f"STATES_OP_RETENTION_DAYS must be a positive integer ≤ {MAX_RETENTION_DAYS}, got {value!r}")
    return value


def store_settings_default_retention() -> int | None:
    """The global default RECORD retention window in days from the current state-store settings.

    ``None`` keeps records forever unless a state sets its own ``retention_days``.
    """
    return states_settings().default_retention_days
