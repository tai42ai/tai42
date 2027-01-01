"""A from-format a test of the real table has to itself, so that other tests' conversions never count in it."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator

import pytest
from tai42_kit.settings import reset_all_settings
from tests._store_sql import execute_store_sql

from .._env_gated_tiers import require_real_pg
from .._platform_chains import apply_platform_chains


async def remove_conversions_from(from_format: str) -> None:
    """Remove every conversion of a from-format that begins with ``from_format``, of every list."""
    await execute_store_sql("DELETE FROM media_conversions WHERE from_format LIKE %s", (f"{from_format}%",))


@pytest.fixture
async def pdf() -> AsyncIterator[str]:
    """A from-format of this test's own, no conversion of it standing; its rows are removed after it."""
    require_real_pg("the real table of the media conversions")
    reset_all_settings()
    await apply_platform_chains()
    from_format = f"application/x-{uuid.uuid4().hex[:12]}"
    yield from_format
    await remove_conversions_from(from_format)


__all__ = ["pdf", "remove_conversions_from"]
