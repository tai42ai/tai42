"""A release closes the LangGraph checkpoint registry the kit keeps for the running loop."""

from __future__ import annotations

from tai42_kit.llm import checkpoint_registry
from tai42_kit.loop_bound import release_loop_bound_resources


async def test_the_checkpoint_registry_is_released():
    checkpoints = checkpoint_registry()
    await checkpoints.get_checkpointer("memory", None)
    assert checkpoints.has_live_resources is True

    await release_loop_bound_resources()

    assert checkpoints.has_live_resources is False
    rebuilt = checkpoint_registry()
    await rebuilt.get_checkpointer("memory", None)
    assert rebuilt.has_live_resources is True

    await release_loop_bound_resources()

    assert rebuilt.has_live_resources is False
