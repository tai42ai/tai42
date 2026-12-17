"""The live backends the ``integration`` tests run against: whether the live Postgres is given, and the failure of a
selected test whose backend is not given."""

from __future__ import annotations

import os

import pytest

REAL_PG_ENV = "TAI42_SKELETON_REAL_PG"
REAL_REDIS_ENV = "TAI42_SKELETON_REAL_REDIS_URL"


def real_pg_given() -> bool:
    """Whether ``TAI42_SKELETON_REAL_PG`` says the ``TAI_DATABASE_DEFAULT_PG_*`` env names a live Postgres."""
    return os.environ.get(REAL_PG_ENV) in ("1", "true", "True")


def require_real_pg(needs: str) -> None:
    """Fail the calling test unless the live Postgres is given; the failure names the variable and ``needs``, what
    only the live backend proves."""
    if not real_pg_given():
        pytest.fail(
            f"{REAL_PG_ENV}=1 is not set: this integration test runs against the live Postgres the "
            f"TAI_DATABASE_DEFAULT_PG_* env names (needs {needs}, no fake); deselect it with -m 'not integration'",
            pytrace=False,
        )


def require_real_redis(needs: str, *, env: str = REAL_REDIS_ENV) -> str:
    """The live Redis URL ``env`` names; fails the calling test when it is unset, naming ``env`` and ``needs``."""
    url = os.environ.get(env)
    if not url:
        pytest.fail(
            f"{env} is not set: this integration test runs against the live Redis it names (needs {needs}, no fake); "
            "deselect it with -m 'not integration'",
            pytrace=False,
        )
    return url
