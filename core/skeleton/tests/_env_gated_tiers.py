"""The env-gated test tiers: a tier the bare host lacks runs only with its variable set, and a test selected without it
fails naming the variable; among them the live backends the ``integration`` tests run against."""

from __future__ import annotations

import os
from typing import NoReturn

import pytest

REAL_PG_ENV = "TAI42_SKELETON_REAL_PG"
REAL_REDIS_ENV = "TAI42_SKELETON_REAL_REDIS_URL"


def _fail_unset(unset: str, why: str, marker: str) -> NoReturn:
    pytest.fail(f"{unset} is not set: {why}; deselect it with -m 'not {marker}'", pytrace=False)


def _opted_in(variable: str) -> bool:
    """Whether the flag ``variable`` is set."""
    return os.environ.get(variable) in ("1", "true", "True")


def require_opted_in(variable: str, why: str, marker: str) -> None:
    """Fail the calling ``marker`` test unless the flag ``variable`` is set; the failure names it and ``why``."""
    if not _opted_in(variable):
        _fail_unset(f"{variable}=1", why, marker)


def real_pg_given() -> bool:
    """Whether ``TAI42_SKELETON_REAL_PG`` says the ``TAI_DATABASE_DEFAULT_PG_*`` env names a live Postgres."""
    return _opted_in(REAL_PG_ENV)


def require_real_pg(needs: str) -> None:
    """Fail the calling test unless the live Postgres is given; the failure names the variable and ``needs``, what
    only the live backend proves."""
    require_opted_in(
        REAL_PG_ENV,
        f"this integration test runs against the live Postgres the TAI_DATABASE_DEFAULT_PG_* env names (needs {needs}, "
        "no fake)",
        "integration",
    )


def require_real_redis(needs: str, *, env: str = REAL_REDIS_ENV) -> str:
    """The live Redis URL ``env`` names; fails the calling test when it is unset, naming ``env`` and ``needs``."""
    url = os.environ.get(env)
    if not url:
        _fail_unset(
            env, f"this integration test runs against the live Redis it names (needs {needs}, no fake)", "integration"
        )
    return url
