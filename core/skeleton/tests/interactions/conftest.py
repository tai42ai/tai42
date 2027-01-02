"""Fixtures shared by the interactions suites: the interactions facet every ask reads, the isolated park driver
registry, the reader of the store's removal events, and a plain text request."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.interactions import (
    AnswerFormat,
    InteractionRequest,
)
from tai42_kit.interactions import park_drivers

from tai42_skeleton.app.build import build_app
from tai42_skeleton.interactions.store import InteractionStore

from .._fakes.preset_ownership import deployment_presets

app = build_app()


@pytest.fixture(autouse=True)
def interactions_facet() -> Iterator[None]:
    """Serve the app's own interactions facet, which an ask reads its run's identity by, and
    one preset; a test that binds an app of its own replaces it."""
    with tai42_app.bound(SimpleNamespace(interactions=app.interactions, presets=deployment_presets("p"))):
        yield


@pytest.fixture
def park_drivers_isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run with no park driver registered; the process-global registry is restored after."""
    monkeypatch.setattr(park_drivers, "_park_drivers", [])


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
