"""The env-gated test tiers: a tier the bare host lacks runs only with its variable set, and a test selected without it
fails naming the variable; among them the live backends the ``integration`` tests run against."""

from __future__ import annotations

import os
from typing import NoReturn

import pytest

REAL_PG_ENV = "TAI42_KIT_REAL_PG"
REAL_REDIS_ENV = "TAI42_KIT_REAL_REDIS_URL"


def _fail_unset(unset: str, why: str, marker: str) -> NoReturn:
    pytest.fail(f"{unset} is not set: {why}; deselect it with -m 'not {marker}'", pytrace=False)


def require_opted_in(variable: str, why: str, marker: str) -> None:
    """Fail the calling ``marker`` test unless the flag ``variable`` is set; the failure names it and ``why``."""
    if os.environ.get(variable) not in ("1", "true", "True"):
        _fail_unset(f"{variable}=1", why, marker)


def require_real_pg(needs: str) -> None:
    """Fail the calling test unless ``TAI42_KIT_REAL_PG`` says the ``TAI_DATABASE_DEFAULT_PG_*`` env names a live
    Postgres; the failure names the variable and ``needs``, what only the live backend proves."""
    require_opted_in(
        REAL_PG_ENV,
        f"this integration test runs against the live Postgres the TAI_DATABASE_DEFAULT_PG_* env names (needs {needs}, "
        "no fake)",
        "integration",
    )


def require_real_redis(needs: str) -> str:
    """The live Redis URL ``TAI42_KIT_REAL_REDIS_URL`` names; fails the calling test when it is unset, naming the
    variable and ``needs``."""
    url = os.environ.get(REAL_REDIS_ENV)
    if not url:
        _fail_unset(
            REAL_REDIS_ENV,
            f"this integration test runs against the live Redis it names (needs {needs}, no fake)",
            "integration",
        )
    return url
