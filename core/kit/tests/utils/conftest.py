"""Fixtures the utils tests share: the jq worker's compiled-program cache emptied around a test."""

from __future__ import annotations

from collections.abc import Iterator

import pytest


@pytest.fixture
def empty_jq_compile_cache() -> Iterator[None]:
    """The jq worker's cache of compiled programs, empty as the test starts and once it ends."""
    from tai42_kit.utils.data import jq_worker

    jq_worker._compiled.clear()
    yield
    jq_worker._compiled.clear()
