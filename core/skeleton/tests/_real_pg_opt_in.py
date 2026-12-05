"""The real-Postgres integration opt-in: whether it is set, and the visible skip of a test that needs it."""

from __future__ import annotations

import os

import pytest

REAL_PG_ENV = "TAI42_SKELETON_REAL_PG"


def real_pg_opted_in() -> bool:
    """Whether ``TAI42_SKELETON_REAL_PG`` turns on the tests that run against a live Postgres."""
    return os.environ.get(REAL_PG_ENV) in ("1", "true", "True")


def require_real_pg(needs: str, *, redis_env: str | None = None) -> None:
    """Skip the calling test visibly unless the opt-in is set and, given ``redis_env``, that variable is set too.

    The reason names ``needs``: what only the live backend proves."""
    if real_pg_opted_in() and (redis_env is None or os.environ.get(redis_env)):
        return
    redis = f" and {redis_env} at a live Redis" if redis_env else ""
    pytest.skip(
        f"real-backend test is opt-in: set {REAL_PG_ENV}=1 and point the TAI_DATABASE_DEFAULT_PG_* env at a live "
        f"Postgres{redis} to run it (needs {needs} — no fake)"
    )
