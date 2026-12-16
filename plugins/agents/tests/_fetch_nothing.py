"""The spill reader of a test whose frames spill nothing."""

from __future__ import annotations


async def fetch_nothing(path: str) -> bytes:
    raise AssertionError(f"read {path}")
