"""A REAL Postgres reading of the baseline's one principal-kind domain and the columns it types.

It is OPT-IN: set ``TAI42_SKELETON_REAL_PG=1`` and point ``TAI_DATABASE_DEFAULT_PG_*`` at a live
Postgres. Without the opt-in the tests SKIP VISIBLY.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import AsyncIterator
from typing import get_args

import psycopg
import pytest
from tai42_contract.access_control import PrincipalKind
from tai42_kit.db import apply_migrations
from tai42_kit.loop_bound import release_loop_bound_resources
from tai42_kit.settings import reset_all_settings
from tests._store_sql import execute_store_sql, fetch_store_value

from tai42_skeleton.db import skeleton_entry

from .._real_pg_opt_in import require_real_pg

pytestmark = pytest.mark.integration

_DOMAIN_CHECK = (
    "SELECT pg_get_constraintdef(c.oid) FROM pg_constraint c JOIN pg_type t ON c.contypid = t.oid "
    "WHERE t.typname = 'principal_kind'"
)
_TYPED_COLUMNS = (
    "SELECT string_agg(table_name || '.' || column_name, ',' ORDER BY table_name, column_name) "
    "FROM information_schema.columns WHERE domain_name = 'principal_kind'"
)


@pytest.fixture
async def principal_id() -> AsyncIterator[str]:
    """A principal id of this test's own, its row removed after it."""
    require_real_pg("the baseline's domain and its CHECK")
    reset_all_settings()
    await apply_migrations([skeleton_entry()])
    user_id = f"kind-{uuid.uuid4().hex[:12]}"
    yield user_id
    await execute_store_sql("DELETE FROM access_control_principals WHERE user_id = %s", (user_id,))
    await release_loop_bound_resources()


async def test_the_domain_holds_exactly_the_contract_s_principal_kinds(principal_id: str) -> None:
    check = await fetch_store_value(_DOMAIN_CHECK)
    assert isinstance(check, str)
    assert tuple(re.findall(r"'(\w+)'::text", check)) == get_args(PrincipalKind)


async def test_every_principal_kind_column_is_typed_by_the_domain(principal_id: str) -> None:
    assert await fetch_store_value(_TYPED_COLUMNS) == (
        "access_control_principals.kind,owner_transfers.former_owner_kind,"
        "principal_ends.administrator_kind,principal_ends.principal_kind"
    )


@pytest.mark.parametrize("kind", get_args(PrincipalKind))
async def test_a_principal_row_admits_each_kind(principal_id: str, kind: str) -> None:
    await execute_store_sql(
        "INSERT INTO access_control_principals (user_id, kind, display_name) VALUES (%s, %s, %s)",
        (principal_id, kind, principal_id),
    )
    stored = await fetch_store_value("SELECT kind FROM access_control_principals WHERE user_id = %s", (principal_id,))
    assert stored == kind


async def test_a_principal_row_refuses_a_kind_outside_the_domain(principal_id: str) -> None:
    with pytest.raises(psycopg.errors.CheckViolation, match="principal_kind"):
        await execute_store_sql(
            "INSERT INTO access_control_principals (user_id, kind, display_name) VALUES (%s, %s, %s)",
            (principal_id, "robot", principal_id),
        )
