"""A question withdrawn by its asker, its session or a person's cancel: what is left of it and what still fires."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
from tai42_contract.errors import ErrorKind, error_kind
from tai42_contract.interactions import AnswerFormat, InteractionRequest, InteractionResponse
from tai42_kit.time_testing import WAIT_TIMEOUT_S

from tai42_skeleton.app.facets.interactions import InteractionsFacet
from tai42_skeleton.app.server import TaiMCP
from tai42_skeleton.interactions import parked_runs, session_ask, withdrawal
from tai42_skeleton.interactions import reaper as reaper_module
from tai42_skeleton.interactions.ask.errors import InteractionCancelledError
from tai42_skeleton.interactions.cancel_response import CANCEL_ANSWERED_BY
from tai42_skeleton.interactions.helper import ask
from tai42_skeleton.interactions.session_ask import session_ask_held
from tai42_skeleton.interactions.withdrawal import cancel_session_ask, withdraw_session_ask
from tai42_skeleton.operations.interactions import cancel_interaction

from .._fakes.caller_identity import deployment_caller
from .._interactions_store import await_add_event, configure_interactions_store
from ._continuation_support import make_wired
from ._neutral_driver import NeutralDriver, neutral_driver

facet = InteractionsFacet(Mock(spec=TaiMCP))


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch, fake_redis: Any, fake_client_ctx: Any) -> SimpleNamespace:
    configure_interactions_store(monkeypatch)
    wired = make_wired(monkeypatch, fake_redis, fake_client_ctx)
    monkeypatch.setattr(parked_runs, "client_ctx", fake_client_ctx)
    monkeypatch.setattr(parked_runs, "interactions_settings", lambda: wired.settings)
    return wired


@pytest.fixture
def driver(park_drivers_isolated: Any) -> NeutralDriver:
    return neutral_driver("resume_tool")


@pytest.fixture
def fired(monkeypatch: pytest.MonkeyPatch, wired: SimpleNamespace, fake_client_ctx: Any) -> list[Any]:
    """Each continuation fired: its ask, its tool, the key it fires under and who resolved the ask."""
    fires: list[Any] = []

    def fire(store: Any, request: InteractionRequest, fingerprint: str | None, response: InteractionResponse) -> None:
        fires.append((request.interaction_id, request.continuation_tool, fingerprint, response.answered_by))

    for module in (withdrawal, session_ask):
        monkeypatch.setattr(module, "client_ctx", fake_client_ctx)
        monkeypatch.setattr(module, "interactions_settings", lambda: wired.settings)
    monkeypatch.setattr(withdrawal, "dispatch_continuation", fire)
    return fires


async def _asked(wired: SimpleNamespace, interaction_id: str = "q", session: str | None = None) -> None:
    """A question of a run, or of ``session``, its continuation that of a registered driver, never parked on."""
    now = datetime.now(UTC)
    request = InteractionRequest(
        interaction_id=interaction_id,
        group_id="g",
        question="?",
        answer_format=AnswerFormat.TEXT,
        reply_to=wired.store.reply_key(interaction_id),
        created_at=now,
        timeout_at=now + timedelta(hours=1),
        expiry_at=now + timedelta(hours=1),
        mode="async",
        continuation_tool="resume_tool",
        continuation_identity="svc-key",
        run_delivery_id=None if session else "rd",
        session=session,
    )
    await wired.store.add(
        wired.fake,
        request,
        idle_ttl=86400,
        continuation_fingerprint="fp-1",
        to="user",
        run_delivery_id=request.run_delivery_id,
    )


async def test_a_question_never_parked_on_is_withdrawn_and_leaves_nothing_owed(
    wired: SimpleNamespace, driver: NeutralDriver, caplog: pytest.LogCaptureFixture
) -> None:
    await _asked(wired)
    assert await driver.index.read_entry("q") is None

    with caplog.at_level(logging.WARNING):
        assert await facet.withdraw_question("q") is True

        assert await wired.store.get_state(wired.fake, "q") is None
        assert await wired.fake.hgetall(wired.store.kill_due_key("q")) == {}
        assert await wired.store.open_run_members(wired.fake, "rd") == []
        assert await wired.fake.zrange(wired.store.pending_expiry_key, 0, -1) == []
        assert await reaper_module.redeliver_due_kills_once() == 0
        assert await reaper_module.reap_expired_parks_once() == 0
    assert caplog.records == []
    assert driver.ended == []


async def _listed(wired: SimpleNamespace) -> list[str]:
    """The questions the group's list holds a copy of."""
    return [entry["interaction_id"] for _entry_id, entry in await wired.fake.xrange(wired.store.group_key("g"))]


async def _withdrawn_by_the_asker(wired: SimpleNamespace) -> None:
    assert await facet.withdraw_question("q") is True


async def _pruned(wired: SimpleNamespace) -> None:
    assert await wired.store.prune_pending(wired.fake, "q", "g") == "pruned"


@pytest.mark.parametrize("withdraw", [_withdrawn_by_the_asker, _pruned])
async def test_a_withdrawn_question_leaves_no_copy_in_its_group_s_list(
    wired: SimpleNamespace, driver: NeutralDriver, withdraw: Callable[[SimpleNamespace], Awaitable[None]]
) -> None:
    await _asked(wired)
    await _asked(wired, "sibling")
    assert await _listed(wired) == ["q", "sibling"]

    await withdraw(wired)

    assert await _listed(wired) == ["sibling"]


async def _withdrawn_by_its_session(wired: SimpleNamespace) -> None:
    assert await withdraw_session_ask("q", "stopped", expiry_at=datetime.now(UTC) + timedelta(hours=1)) is True


async def _cancelled_by_a_person(wired: SimpleNamespace) -> None:
    assert await cancel_session_ask(wired.fake, wired.store, "q", "g") is True


@pytest.mark.parametrize(
    ("withdraw", "cause"), [(_withdrawn_by_its_session, "stopped"), (_cancelled_by_a_person, "cancelled")]
)
async def test_a_session_s_withdrawn_question_leaves_its_cause_and_no_copy_of_its_text(
    wired: SimpleNamespace, fired: list[Any], withdraw: Callable[[SimpleNamespace], Awaitable[None]], cause: str
) -> None:
    await _asked(wired, session="s-1")
    await _asked(wired, "sibling", session="s-1")

    await withdraw(wired)

    assert await _listed(wired) == ["sibling"]
    assert await wired.store.get_state(wired.fake, "q") is None
    assert await wired.store.withdrawn_mark(wired.fake, "q") == cause
    assert await session_ask_held("q") is True


async def test_a_cancelled_session_ask_s_continuation_fires_from_what_was_read_before_its_state_went(
    wired: SimpleNamespace, fired: list[Any]
) -> None:
    await _asked(wired, session="s-1")

    await _cancelled_by_a_person(wired)

    assert fired == [("q", "resume_tool", "fp-1", CANCEL_ANSWERED_BY)]
    due = await wired.store.claim_continuation_retry(wired.fake, "q", datetime.now(UTC) + timedelta(hours=1), 1, 1)
    assert (due.tool, due.fingerprint, due.answered_by, due.session) == (
        "resume_tool",
        "fp-1",
        CANCEL_ANSWERED_BY,
        "s-1",
    )


async def test_a_question_gone_or_answered_is_none_to_withdraw(wired: SimpleNamespace, driver: NeutralDriver) -> None:
    assert await facet.withdraw_question("q") is False

    await _asked(wired)
    answer = InteractionResponse(interaction_id="q", answer="yes", answered_by="alice", answered_at=datetime.now(UTC))
    assert await wired.store.record_answer(
        wired.fake, answer, "g", 60, continuation_horizon=3600, continuation_first_attempt_at_ms=1
    )

    assert await facet.withdraw_question("q") is False
    kept = await wired.store.get_state(wired.fake, "q")
    assert kept is not None
    assert kept.status == "answered"


async def test_without_an_interactions_store_there_is_none_to_withdraw(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(parked_runs, "interactions_store_configured", lambda: False)

    assert await facet.withdraw_question("q") is False


async def test_a_cancelled_question_ends_its_asker_s_wait_at_once_as_cancelled(wired: SimpleNamespace) -> None:
    async def _asked_and_waited() -> BaseException:
        with pytest.raises(InteractionCancelledError) as raised:
            await ask("proceed?", timeout=2 * WAIT_TIMEOUT_S)
        return raised.value

    asker = asyncio.create_task(_asked_and_waited())
    interaction_id, _ = await await_add_event(wired.fake, wired.store)
    with deployment_caller():
        assert (await cancel_interaction(interaction_id))["status"] == "cancelled"

    ended = await asyncio.wait_for(asker, WAIT_TIMEOUT_S)

    assert str(ended) == f"ask {interaction_id} was withdrawn (cancelled)"
    assert error_kind(ended) is ErrorKind.CANCELLED


async def test_a_cancel_s_reply_outlives_the_deadline_by_the_wait_s_grace_alone(wired: SimpleNamespace) -> None:
    now = datetime.now(UTC)
    reply_key = wired.store.reply_key("q")
    request = InteractionRequest(
        interaction_id="q",
        group_id="g",
        question="?",
        answer_format=AnswerFormat.TEXT,
        reply_to=reply_key,
        created_at=now,
        timeout_at=now + timedelta(seconds=60),
    )
    await wired.store.add(wired.fake, request, idle_ttl=86400)

    with deployment_caller():
        await cancel_interaction("q")

    assert 0 < await wired.fake.ttl(reply_key) <= 60 + wired.settings.blocking_grace_seconds


async def test_an_asker_s_own_prune_leaves_no_reply(wired: SimpleNamespace, driver: NeutralDriver) -> None:
    await _asked(wired)

    await _pruned(wired)

    assert await wired.fake.lrange(wired.store.reply_key("q"), 0, -1) == []
