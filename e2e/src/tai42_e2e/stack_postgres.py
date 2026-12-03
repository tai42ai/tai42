"""A direct connection to a stack's own Postgres database."""

from __future__ import annotations

import psycopg

from tai42_e2e.topology import StackResources


def connect_stack_postgres(resources: StackResources) -> psycopg.Connection:
    """A connection to the stack's database, as the stack's own Postgres user."""
    return psycopg.connect(
        host=resources.pg_host,
        port=resources.pg_port,
        user=resources.pg_user,
        password=resources.pg_password,
        dbname=resources.pg_db,
    )
