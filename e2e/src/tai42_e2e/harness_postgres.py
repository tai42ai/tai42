"""A database on the harness's shared Postgres server: a direct connection, and the migration runner's settings."""

from __future__ import annotations

import psycopg
from pydantic import SecretStr
from tai42_kit.clients import PostgresConnectionSettings

from tai42_e2e.settings import HarnessSettings


def connect_harness_postgres(harness: HarnessSettings, dbname: str, *, autocommit: bool = False) -> psycopg.Connection:
    """A connection to ``dbname`` on the harness Postgres, as the harness's own user."""
    return psycopg.connect(
        host=harness.pg_host,
        port=harness.pg_port,
        user=harness.pg_user,
        password=harness.pg_password,
        dbname=dbname,
        autocommit=autocommit,
    )


def harness_postgres_settings(harness: HarnessSettings, dbname: str) -> PostgresConnectionSettings:
    """DDL-privileged settings for the migration runner, pointed at ``dbname`` on the harness Postgres
    as the harness's own user: explicit per-entry settings, never an env-prefix resolution."""
    return PostgresConnectionSettings(
        pg_host=harness.pg_host,
        pg_port=harness.pg_port,
        pg_db=dbname,
        pg_user=harness.pg_user,
        pg_password=SecretStr(harness.pg_password),
    )
