"""Harness self-test for the stack's service database: ``allocate_service_pg_db`` creates an empty database of its
own on the stack's Postgres server, apart from the migrated clone, and releasing the allocation drops it."""

from __future__ import annotations

from pathlib import Path

import psycopg
import pytest

from tai42_e2e import Infra
from tai42_e2e.harness import allocate_resources, release_resources
from tai42_e2e.stack_postgres import connect_service_postgres

pytestmark = [pytest.mark.backendless, pytest.mark.needs("store:redis", "store:postgres")]

_RELATIONS = "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'public'"


def test_the_service_database_is_empty_and_dropped_with_the_allocation(infra: Infra, tmp_path: Path) -> None:
    resources = allocate_resources(infra, tmp_path, allocate_service_pg_db=True)
    try:
        assert resources.service_pg_db is not None
        assert resources.service_pg_db != resources.pg_db
        with connect_service_postgres(resources) as conn, conn.cursor() as cur:
            cur.execute(_RELATIONS)
            assert cur.fetchone() == (0,)
    finally:
        release_resources(infra, resources)
    with pytest.raises(psycopg.OperationalError, match="does not exist"):
        connect_service_postgres(resources).close()


def test_a_stack_allocated_without_it_has_no_service_database(infra: Infra, tmp_path: Path) -> None:
    resources = allocate_resources(infra, tmp_path)
    try:
        assert resources.service_pg_db is None
        with pytest.raises(RuntimeError, match="the stack has no service database"):
            connect_service_postgres(resources)
    finally:
        release_resources(infra, resources)
