"""What a database's schema holds, read over a direct connection: its tables and its migration history."""

from __future__ import annotations

from tai42_e2e.harness_postgres import connect_harness_postgres
from tai42_e2e.settings import HarnessSettings


def public_tables(harness: HarnessSettings, dbname: str) -> set[str]:
    """The names of the base tables in ``dbname``'s ``public`` schema."""
    with connect_harness_postgres(harness, dbname) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'public' AND table_type = 'BASE TABLE'"
        )
        return {row[0] for row in cur.fetchall()}


def history_components(harness: HarnessSettings, dbname: str) -> set[str]:
    """Every component ``dbname``'s ``tai_schema_history`` records a migration of."""
    with connect_harness_postgres(harness, dbname) as conn, conn.cursor() as cur:
        cur.execute("SELECT DISTINCT component FROM tai_schema_history")
        return {row[0] for row in cur.fetchall()}
