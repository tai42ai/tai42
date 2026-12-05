"""Shared fixtures of the sessions operation's tests: a fake versioned store and an empty kind registry."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from tai42_skeleton.sessions.kind_registry import abort_staging, reset_kind_registry


@pytest.fixture(autouse=True)
def _empty_kind_registry() -> Iterator[None]:
    abort_staging()
    reset_kind_registry()
    yield
    abort_staging()
    reset_kind_registry()
