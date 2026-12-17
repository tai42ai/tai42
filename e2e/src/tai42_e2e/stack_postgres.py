"""A direct connection to a stack's own Postgres databases."""

from __future__ import annotations

import psycopg

from tai42_e2e.topology import StackResources


def connect_stack_postgres(resources: StackResources) -> psycopg.Connection:
    """A connection to the stack's database, as the stack's own Postgres user."""
    return _connect(resources, resources.pg_db)


def connect_service_postgres(resources: StackResources) -> psycopg.Connection:
    """A connection to the stack's service database, as the stack's own Postgres user."""
    if resources.service_pg_db is None:
        raise RuntimeError("the stack has no service database: allocate it with allocate_service_pg_db=True")
    return _connect(resources, resources.service_pg_db)


def _connect(resources: StackResources, dbname: str) -> psycopg.Connection:
    return psycopg.connect(
        host=resources.pg_host,
        port=resources.pg_port,
        user=resources.pg_user,
        password=resources.pg_password,
        dbname=dbname,
    )
