"""The interactions store a test runs against: its presence gate, a pending question's state and its events."""

from __future__ import annotations

import pytest
from tai42_kit.time_testing import condition_holds_within_bound


def configure_interactions_store(monkeypatch: pytest.MonkeyPatch) -> None:
    """Mark the interactions store configured, so its presence gate passes; a fake connection stands in."""
    monkeypatch.setenv("INTERACTIONS_REDIS_URL", "redis://localhost:6379/0")


def pending_question_store(monkeypatch: pytest.MonkeyPatch, fake_redis, fake_client_ctx, interaction_id: str):
    """The store a delivery reads its question's status from and reports its exit to: the fake, the question pending.

    The delivery's own connections open on ``fake_redis``; returns the store whose state key holds the pending status.
    """
    from tai42_skeleton.interactions import helper as helper_module
    from tai42_skeleton.interactions.store import InteractionStore

    monkeypatch.setattr(helper_module, "client_ctx", fake_client_ctx)
    store = InteractionStore("tai:interactions")
    fake_redis._hset(store.state_key(interaction_id), mapping={"status": "pending"})
    return store


async def await_add_event(fake_redis, store) -> tuple[str, str]:
    """Poll the events stream until an ``interaction.add`` event appears and
    return its ``(interaction_id, group_id)``; fail the test on timeout."""
    found: list[tuple[str, str]] = []

    async def seen() -> bool:
        for _entry_id, fields in await fake_redis.xrange(store.events_key):
            if fields.get("type") == "interaction.add":
                found.append((fields["interaction_id"], fields["group_id"]))
                return True
        return False

    assert await condition_holds_within_bound(seen), "no interaction.add event was written"
    return found[0]
