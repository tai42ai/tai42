"""A committed connector write reaches every worker: mounted here through the reload gate, then sent to the fleet."""

from __future__ import annotations

from typing import Any

import pytest

from tai42_skeleton.app import instance
from tai42_skeleton.app.reload_gate import reload_gate
from tai42_skeleton.connectors.fleet import remount_on_every_worker
from tai42_skeleton.operations._broadcast import FleetBroadcastError

from .._fakes.bus import FakeBus

SENT = {"op": "connector_changed", "connector_id": "acme"}


@pytest.fixture
def bus(monkeypatch: pytest.MonkeyPatch) -> FakeBus:
    bus = FakeBus(origin="serve-test", remotes=["serve-other"])
    monkeypatch.setattr(instance.app, "_bus", bus)
    return bus


async def test_the_connector_is_mounted_here_under_the_gate_and_sent_to_the_fleet(
    monkeypatch: pytest.MonkeyPatch, bus: FakeBus
) -> None:
    mounted: list[tuple[str, bool]] = []

    async def remount(connector_id: str) -> list[dict[str, Any]]:
        mounted.append((connector_id, reload_gate.reloading))
        return []

    monkeypatch.setattr(instance.app, "_remount_connector", remount)

    await remount_on_every_worker("acme")

    assert mounted == [("acme", True)]
    assert [op for op, _targets, _local in bus.publish_calls] == [SENT]


async def test_a_mount_that_fails_here_is_still_sent_and_raises(monkeypatch: pytest.MonkeyPatch, bus: FakeBus) -> None:
    async def remount(connector_id: str) -> list[dict[str, Any]]:
        raise RuntimeError("the store is away")

    monkeypatch.setattr(instance.app, "_remount_connector", remount)

    with pytest.raises(FleetBroadcastError, match="the store is away"):
        await remount_on_every_worker("acme")

    assert [op for op, _targets, _local in bus.publish_calls] == [SENT]
