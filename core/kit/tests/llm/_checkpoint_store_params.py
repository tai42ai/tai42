"""Every registered checkpoint store as a test parameter, and the connection string a test reaches each by: the ones
that need a real backend run in the ``integration`` pass, the rest in the unit pass."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

import pytest

from tai42_kit.llm.checkpoint import checkpoint_providers

from ..real_backends import require_real_pg  # noqa: TID252 shared across the suite's packages
from ._real_redis import real_redis_url

_REAL_BACKEND_STORES: frozenset[str] = frozenset({"redis", "postgres"})


def checkpoint_store_params() -> list[Any]:
    """The registered stores' names, each real-backend one marked ``integration``."""
    return [
        pytest.param(name, marks=pytest.mark.integration) if name in _REAL_BACKEND_STORES else name
        for name in checkpoint_providers()
    ]


def real_store_conn_string(provider: str) -> str:
    """The live backend's connection string of the real-backend store ``provider``; fails the calling test, naming the
    variable, when the backend is not given."""
    if provider == "redis":
        return real_redis_url()
    require_real_pg("the Postgres checkpoint saver's tables and SQL")
    from tai42_kit.db import database_settings

    return database_settings("default").pg_dsn


def checkpoint_store_conn_string(provider: str, tmp: Path) -> str | None:
    """The connection string of the registered store ``provider``, its sqlite file under ``tmp``."""
    if provider in _REAL_BACKEND_STORES:
        return real_store_conn_string(provider)
    if provider == "sqlite":
        pytest.importorskip("aiosqlite")
        return str(tmp / "checkpoints.db")
    # The in-process stores take no connection; the probe stores keep one store per string.
    return f"probe-{uuid.uuid4().hex}" if provider.startswith("probe") else None
