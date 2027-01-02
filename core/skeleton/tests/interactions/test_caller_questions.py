"""Which of the questions given are open and asked of the caller, as the interactions facet reads them now."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, Literal
from unittest.mock import Mock

import pytest
from tai42_contract.interactions import AnswerFormat, InteractionRequest, InteractionResponse

from tai42_skeleton.app.facets.interactions import InteractionsFacet
from tai42_skeleton.app.server import TaiMCP
from tai42_skeleton.interactions import caller_questions as caller_questions_module
from tai42_skeleton.interactions.store import InteractionStore

facet = InteractionsFacet(Mock(spec=TaiMCP))


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch, fake_redis: Any, fake_client_ctx: Any) -> InteractionStore:
    settings = SimpleNamespace(key_prefix="c:", redis=SimpleNamespace(redis_url="redis://test"))
    monkeypatch.setattr(caller_questions_module, "client_ctx", fake_client_ctx)
    monkeypatch.setattr(caller_questions_module, "interactions_settings", lambda: settings)
    monkeypatch.setattr(caller_questions_module, "interactions_store_configured", lambda: True)
    return InteractionStore("c:")


async def _ask(fake_redis: Any, store: InteractionStore, iid: str, to: Literal["user", "caller"]) -> None:
    now = datetime.now(UTC)
    request = InteractionRequest(
        interaction_id=iid,
        group_id=f"g-{iid}",
        question="?",
        answer_format=AnswerFormat.TEXT,
        reply_to=store.reply_key(iid),
        created_at=now,
        timeout_at=now + timedelta(hours=1),
        mode="async",
        continuation_tool="resume_tool",
        continuation_identity="svc-key",
        expiry_at=now + timedelta(hours=1),
    )
    await store.add(fake_redis, request, idle_ttl=60, to=to)


async def test_the_open_questions_asked_of_the_caller_are_named_in_the_order_given(store, fake_redis) -> None:
    asked: dict[str, Literal["user", "caller"]] = {"c1": "caller", "u1": "user", "c2": "caller", "c3": "caller"}
    for iid, to in asked.items():
        await _ask(fake_redis, store, iid, to)
    answered = InteractionResponse(interaction_id="c2", answer="yes", answered_by="p", answered_at=datetime.now(UTC))
    assert await store.record_answer(
        fake_redis, answered, "g-c2", 60, continuation_horizon=60, continuation_first_attempt_at_ms=0
    )

    assert await facet.caller_questions(["c3", "u1", "gone", "c2", "c1"]) == ["c3", "c1"]
    assert await facet.caller_questions([]) == []


async def test_with_no_store_no_question_is_the_callers(store, fake_redis, monkeypatch) -> None:
    await _ask(fake_redis, store, "c1", "caller")
    monkeypatch.setattr(caller_questions_module, "interactions_store_configured", lambda: False)

    assert await facet.caller_questions(["c1"]) == []
