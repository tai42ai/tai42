"""Fixtures shared by the interactions suites: the isolated park give-up handler registry, the reader of the store's
removal events, and a plain text request."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest
from tai42_contract.interactions import (
    AnswerFormat,
    InteractionRequest,
)
from tai42_kit.interactions import park_giveup

from tai42_skeleton.interactions import InteractionStore


@pytest.fixture
def park_giveup_handlers_isolated() -> Iterator[None]:
    """Run with no park give-up handler registered; the process-global registry is restored after."""
    saved = list(park_giveup._park_giveup_handlers)
    park_giveup._park_giveup_handlers.clear()
    yield
    park_giveup._park_giveup_handlers[:] = saved


async def removed_interaction_ids(fake_redis, store: InteractionStore) -> list[str]:
    """The interaction ids of the store's ``interaction.removed`` events, in stream order."""
    events = await fake_redis.xrange(store.events_key)
    return [f["interaction_id"] for _id, f in events if f.get("type") == "interaction.removed"]


def text_request(iid: str, gid: str, store: InteractionStore, budget: int = 60) -> InteractionRequest:
    """A text question in group ``gid``, answered on the store's reply key, timing out ``budget`` seconds from now."""
    now = datetime.now(UTC)
    return InteractionRequest(
        interaction_id=iid,
        group_id=gid,
        question="proceed?",
        answer_format=AnswerFormat.TEXT,
        reply_to=store.reply_key(iid),
        created_at=now,
        timeout_at=now + timedelta(seconds=budget),
    )
