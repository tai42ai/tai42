"""The fleet's shared values: a named text every worker of one fleet reads and writes, and no other fleet sees."""

from __future__ import annotations

import pytest

from tai42_skeleton.app.bus import WorkerBus

from .conftest import make_bus

pytestmark = pytest.mark.usefixtures("wire_bus_client")


async def test_a_name_never_shared_holds_no_value() -> None:
    assert await make_bus().shared_value("test-name") is None


async def test_a_value_one_worker_shares_is_read_by_another_worker_of_the_fleet() -> None:
    await make_bus().share_value("test-name", "first")
    await make_bus().share_value("test-name", "second")

    assert await make_bus().shared_value("test-name") == "second"


async def test_a_value_shared_in_one_fleet_is_not_seen_by_another() -> None:
    await make_bus("one").share_value("test-name", "one's value")

    assert await make_bus("two").shared_value("test-name") is None
    assert await make_bus("one").shared_value("test-name") == "one's value"


async def test_a_busless_bus_holds_its_own_values_and_a_new_one_starts_empty() -> None:
    bus = WorkerBus.local()
    await bus.share_value("test-name", "held")

    assert await bus.shared_value("test-name") == "held"
    assert await WorkerBus.local().shared_value("test-name") is None
