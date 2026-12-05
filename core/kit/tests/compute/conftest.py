"""Fixtures the compute tests share: a started one-worker pool, and the process's pool held to one worker."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from tai42_kit.compute import ComputePool
from tai42_kit.compute.testing import one_compute_worker


@pytest.fixture
def pool() -> Iterator[ComputePool]:
    """A started one-worker pool, stopped once the test ends."""
    pool = ComputePool(1, max_tasks=10_000)
    pool.start()
    yield pool
    pool.stop()


@pytest.fixture
def pool_of_one_worker() -> Iterator[None]:
    """The process's compute pool sized to one worker, with no pool running as the test starts or once it ends."""
    with one_compute_worker():
        yield
