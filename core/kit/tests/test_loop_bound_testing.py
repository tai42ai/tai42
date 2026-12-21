"""The loop release for tests: what the running loop holds is released as the block exits, however it exits."""

from __future__ import annotations

import pytest

from tai42_kit.loop_bound import LoopRegistryMap, ResourceRegistry
from tai42_kit.loop_bound_testing import loop_bound_resources_released_at_exit

from .loop_bound._registries import closer, registry_with


async def test_the_loop_s_resources_are_released_as_the_block_exits() -> None:
    log: list[str] = []
    rmap: LoopRegistryMap[ResourceRegistry] = LoopRegistryMap(ResourceRegistry)

    async with loop_bound_resources_released_at_exit():
        registry = await registry_with(rmap, closer(log, "registry"))
        assert log == []

    assert log == ["registry"]
    assert registry.has_live_resources is False


async def test_the_loop_s_resources_are_released_when_the_block_raises() -> None:
    log: list[str] = []
    rmap: LoopRegistryMap[ResourceRegistry] = LoopRegistryMap(ResourceRegistry)

    async def lease_then_fail() -> None:
        async with loop_bound_resources_released_at_exit():
            await registry_with(rmap, closer(log, "registry"))
            raise RuntimeError("the block failed")

    with pytest.raises(RuntimeError, match="the block failed"):
        await lease_then_fail()

    assert log == ["registry"]
