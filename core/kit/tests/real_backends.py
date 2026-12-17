"""The live backends the ``integration`` tests run against, and the failure of a selected test whose backend is not
given."""

from __future__ import annotations

import os

import pytest

REAL_PG_ENV = "TAI42_KIT_REAL_PG"
REAL_REDIS_ENV = "TAI42_KIT_REAL_REDIS_URL"


def require_real_pg(needs: str) -> None:
    """Fail the calling test unless ``TAI42_KIT_REAL_PG`` says the ``TAI_DATABASE_DEFAULT_PG_*`` env names a live
    Postgres; the failure names the variable and ``needs``, what only the live backend proves."""
    if os.environ.get(REAL_PG_ENV) not in ("1", "true", "True"):
        pytest.fail(
            f"{REAL_PG_ENV}=1 is not set: this integration test runs against the live Postgres the "
            f"TAI_DATABASE_DEFAULT_PG_* env names (needs {needs}, no fake); deselect it with -m 'not integration'",
            pytrace=False,
        )


def require_real_redis(needs: str) -> str:
    """The live Redis URL ``TAI42_KIT_REAL_REDIS_URL`` names; fails the calling test when it is unset, naming the
    variable and ``needs``."""
    url = os.environ.get(REAL_REDIS_ENV)
    if not url:
        pytest.fail(
            f"{REAL_REDIS_ENV} is not set: this integration test runs against the live Redis it names (needs {needs}, "
            "no fake); deselect it with -m 'not integration'",
            pytrace=False,
        )
    return url
