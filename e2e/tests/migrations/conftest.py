"""Fixtures the migration suites share: the reachable admin connection to the harness's Postgres."""

from __future__ import annotations

import pytest

from tai42_e2e.pg import PostgresAdmin
from tai42_e2e.settings import HarnessSettings


@pytest.fixture(scope="module")
def pg_admin(harness_settings: HarnessSettings) -> PostgresAdmin:
    admin = PostgresAdmin(harness_settings)
    admin.check_reachable()
    return admin
