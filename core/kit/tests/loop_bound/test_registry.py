"""Loop-keyed registry machinery: epoch scoping, the close of a retired epoch's registries, and a registry's
close of every resource it holds."""

import asyncio

import pytest

from tai42_kit.clients.base import advance_client_epoch, current_client_epoch
from tai42_kit.loop_bound import (
    LoopRegistryMap,
    ResourceRegistry,
    close_retired_registries,
    release_loop_bound_resources,
)

from ._registries import closer, registry_with


def _held_epochs(rmap: LoopRegistryMap[ResourceRegistry]) -> set[int]:
    return set(rmap._registries.get(asyncio.get_running_loop(), {}))


async def test_closing_a_retired_epoch_closes_and_drops_only_that_epoch_of_every_map():
    log: list[str] = []
    first: LoopRegistryMap[ResourceRegistry] = LoopRegistryMap(ResourceRegistry)
    second: LoopRegistryMap[ResourceRegistry] = LoopRegistryMap(ResourceRegistry)
    await registry_with(first, closer(log, "first-retired"))
    await registry_with(second, closer(log, "second-retired"))
    retired = advance_client_epoch()
    current_first = await registry_with(first, closer(log, "first-current"))
    current_second = await registry_with(second, closer(log, "second-current"))

    await close_retired_registries(retired)

    assert sorted(log) == ["first-retired", "second-retired"]
    assert _held_epochs(first) == _held_epochs(second) == {current_client_epoch()}
    assert current_first.has_live_resources is True
    assert current_second.has_live_resources is True


async def test_closing_the_current_epoch_is_refused():
    rmap: LoopRegistryMap[ResourceRegistry] = LoopRegistryMap(ResourceRegistry)
    registry = await registry_with(rmap, closer([], "current"))
    with pytest.raises(ValueError, match="current epoch"):
        await close_retired_registries(current_client_epoch())
    assert registry.has_live_resources is True


async def test_a_failing_retired_close_is_raised_after_every_other_map_closed():
    log: list[str] = []
    failing: LoopRegistryMap[ResourceRegistry] = LoopRegistryMap(ResourceRegistry)
    healthy: LoopRegistryMap[ResourceRegistry] = LoopRegistryMap(ResourceRegistry)
    await registry_with(failing, closer(log, "failing", fails=True))
    await registry_with(healthy, closer(log, "healthy"))
    retired = advance_client_epoch()

    with pytest.raises(ExceptionGroup, match="errors closing the retired epoch's loop-bound registries") as excinfo:
        await close_retired_registries(retired)

    assert sorted(log) == ["failing", "healthy"]
    assert len(excinfo.value.exceptions) == 1
    assert _held_epochs(failing) == _held_epochs(healthy) == set()


async def test_a_retired_epoch_with_no_registry_on_the_loop_closes_nothing():
    rmap: LoopRegistryMap[ResourceRegistry] = LoopRegistryMap(ResourceRegistry)
    retired = advance_client_epoch()
    current = await registry_with(rmap, closer([], "current"))
    await close_retired_registries(retired)
    assert current.has_live_resources is True


async def test_a_map_across_epochs_serves_one_registry_that_no_retire_closes():
    log: list[str] = []
    rmap: LoopRegistryMap[ResourceRegistry] = LoopRegistryMap(ResourceRegistry, across_epochs=True)
    registry = await registry_with(rmap, closer(log, "across"))
    retired = advance_client_epoch()
    assert rmap.current() is registry
    await close_retired_registries(retired)
    assert log == []
    assert registry.has_live_resources is True


async def test_a_map_across_epochs_is_closed_by_the_loop_s_release():
    log: list[str] = []
    rmap: LoopRegistryMap[ResourceRegistry] = LoopRegistryMap(ResourceRegistry, across_epochs=True)
    registry = await registry_with(rmap, closer(log, "across"))
    advance_client_epoch()
    await release_loop_bound_resources()
    assert log == ["across"]
    assert registry.has_live_resources is False
    assert rmap.current() is not registry


async def test_the_release_closes_the_epochs_registries_before_those_kept_across_epochs():
    log: list[str] = []
    across: LoopRegistryMap[ResourceRegistry] = LoopRegistryMap(ResourceRegistry, across_epochs=True)
    per_epoch: LoopRegistryMap[ResourceRegistry] = LoopRegistryMap(ResourceRegistry)
    await registry_with(across, closer(log, "across"))
    await registry_with(per_epoch, closer(log, "per-epoch"))
    await release_loop_bound_resources()
    assert log == ["per-epoch", "across"]


async def test_current_rebuilds_per_epoch():
    rmap: LoopRegistryMap[ResourceRegistry] = LoopRegistryMap(ResourceRegistry)
    first = rmap.current()
    assert rmap.current() is first  # same epoch -> same registry
    advance_client_epoch()
    second = rmap.current()
    assert second is not first  # new epoch -> fresh registry


async def test_close_all_closes_every_resource_and_raises_the_failed_closes_together():
    reg = ResourceRegistry()

    async def _ok():
        pass

    async def _boom():
        raise RuntimeError("close failed")

    reg._resources = {"k1": (object(), _ok), "k2": (object(), _boom)}
    reg._locks = {"k1": asyncio.Lock(), "k2": asyncio.Lock()}
    with pytest.raises(ExceptionGroup) as ei:
        await reg.close_all()
    assert len(ei.value.exceptions) == 1
    # The registry is cleared even though one close failed.
    assert reg._resources == {}
    assert reg._locks == {}


async def test_close_all_closes_every_resource_and_empties_the_registry():
    reg = ResourceRegistry()

    async def _ok():
        pass

    reg._resources = {"k1": (object(), _ok)}
    await reg.close_all()
    assert reg._resources == {}


async def test_close_all_skips_a_resource_kept_without_a_closer():
    reg = ResourceRegistry()
    # A resource registered without a closer is skipped, not called.
    reg._resources = {"k1": (object(), None)}
    await reg.close_all()
    assert reg._resources == {}
