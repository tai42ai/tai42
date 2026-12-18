"""A direct connection to a stack's own Postgres databases."""

from __future__ import annotations

from typing import Any

import psycopg

from tai42_e2e.topology import StackResources


def connect_stack_postgres(resources: StackResources) -> psycopg.Connection:
    """A connection to the stack's database, as the stack's own Postgres user."""
    return psycopg.connect(**_connection_params(resources, resources.pg_db))


async def connect_stack_postgres_async(resources: StackResources) -> psycopg.AsyncConnection:
    """An async connection to the stack's database, as the stack's own Postgres user."""
    return await psycopg.AsyncConnection.connect(**_connection_params(resources, resources.pg_db))


def connect_service_postgres(resources: StackResources) -> psycopg.Connection:
    """A connection to the stack's service database, as the stack's own Postgres user."""
    if resources.service_pg_db is None:
        raise RuntimeError("the stack has no service database: allocate it with allocate_service_pg_db=True")
    return psycopg.connect(**_connection_params(resources, resources.service_pg_db))


def _connection_params(resources: StackResources, dbname: str) -> dict[str, Any]:
    return {
        "host": resources.pg_host,
        "port": resources.pg_port,
        "user": resources.pg_user,
        "password": resources.pg_password,
        "dbname": dbname,
    }
