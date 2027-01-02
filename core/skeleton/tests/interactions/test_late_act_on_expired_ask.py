"""A late act on a question that expired: no door says that someone answered it."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.interactions import AnswerFormat, InteractionRequest, InteractionResponse

import tai42_skeleton.routers.interactions as router
from tai42_skeleton.interactions import reaper as reaper_module
from tai42_skeleton.interactions.continuation_dispatch import EXPIRY_ANSWER, EXPIRY_ANSWERED_BY
from tai42_skeleton.operations import interactions as ops
from tai42_skeleton.operations.errors import ConflictError

from .._fakes.caller_identity import bound_caller_identity
from .._interaction_doors import wire_door_client, wire_door_settings
from .._interactions_store import configure_interactions_store
from ..routers.interactions._harness import make_request
from ._continuation_support import await_continuation_tasks, make_wired

_EXPIRED = "^ask late-1 expired$"

each_question = pytest.mark.parametrize("sensitive", [True, False], ids=["sensitive", "not sensitive"])


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch, fake_redis: Any, fake_client_ctx: Any) -> SimpleNamespace:
    configure_interactions_store(monkeypatch)
    wired = make_wired(monkeypatch, fake_redis, fake_client_ctx)
    wire_door_client(monkeypatch, fake_client_ctx)
    wire_door_settings(monkeypatch, wired.settings)
    monkeypatch.setattr(reaper_module, "dispatch_continuation", lambda *_fired: None)
    return wired


async def _asked(wired: SimpleNamespace, *, sensitive: bool) -> None:
    """The question ``late-1``, past its deadline and still open, its callback ticket ``TKT``."""
    now = datetime.now(UTC)
    request = InteractionRequest(
        interaction_id="late-1",
        group_id="g",
        question="?",
        answer_format=AnswerFormat.CONFIRM,
        reply_to=wired.store.reply_key("late-1"),
        created_at=now,
        timeout_at=now + timedelta(hours=1),
        mode="async",
        continuation_tool="resume_tool",
        continuation_identity="svc-key",
        expiry_at=now - timedelta(seconds=1),
        on_expiry="resume",
        sensitive=sensitive,
    )
    await wired.store.add(
        wired.fake, request, idle_ttl=86400, continuation_fingerprint="fp-1", ticket="TKT", ticket_ttl=3600
    )


async def _expired(wired: SimpleNamespace, *, sensitive: bool) -> None:
    await _asked(wired, sensitive=sensitive)
    assert await reaper_module.reap_expired_parks_once() == 1
    await await_continuation_tasks()


@each_question
async def test_a_late_answer_is_told_the_question_expired(wired: SimpleNamespace, sensitive: bool) -> None:
    await _expired(wired, sensitive=sensitive)

    with bound_caller_identity("late", is_admin=True), pytest.raises(ConflictError, match=_EXPIRED):
        await ops.answer_interaction("late-1", True)


@each_question
async def test_an_answer_that_lost_its_claim_to_the_expiry_is_told_the_question_expired(
    wired: SimpleNamespace, sensitive: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _asked(wired, sensitive=sensitive)

    async def _after_the_expiry(*_claim: Any, **_timing: Any) -> bool:
        assert await wired.store.record_answer(
            wired.fake,
            InteractionResponse(
                interaction_id="late-1",
                answer=EXPIRY_ANSWER,
                answered_by=EXPIRY_ANSWERED_BY,
                answered_at=datetime.now(UTC),
            ),
            "g",
            60,
            continuation_horizon=3600,
            continuation_first_attempt_at_ms=1,
        )
        return False

    monkeypatch.setattr(ops, "_claim_storable_answer", _after_the_expiry)
    with bound_caller_identity("late", is_admin=True), pytest.raises(ConflictError, match=_EXPIRED):
        await ops.answer_interaction("late-1", True)


@each_question
async def test_a_late_cancel_is_told_the_question_expired(wired: SimpleNamespace, sensitive: bool) -> None:
    await _expired(wired, sensitive=sensitive)

    with bound_caller_identity("late", is_admin=True), pytest.raises(ConflictError, match=_EXPIRED):
        await ops.cancel_interaction("late-1")


@each_question
async def test_a_late_answer_over_the_callback_is_answered_as_to_a_question_that_is_gone(
    wired: SimpleNamespace, sensitive: bool
) -> None:
    await _expired(wired, sensitive=sensitive)
    ticket = {"ticket": "TKT"}

    posted = await router.callback(make_request("POST", path_params=ticket))
    page = await router.callback(make_request("GET", path_params=ticket))

    assert (posted.status_code, bytes(posted.body)) == (404, b'{"error":"not found"}')
    assert page.status_code == 404


async def test_a_sensitive_question_s_expiry_is_kept_with_its_marker_alone(wired: SimpleNamespace) -> None:
    await _expired(wired, sensitive=True)
    expired = await wired.store.get_state(wired.fake, "late-1")
    assert expired.response is not None
    assert (expired.response.answer, expired.response.answered_by) == (EXPIRY_ANSWER, EXPIRY_ANSWERED_BY)


async def test_a_sensitive_question_s_answer_is_never_kept(wired: SimpleNamespace) -> None:
    await _asked(wired, sensitive=True)
    # A person's answer that reads as the marker is an answer all the same, and is kept nowhere.
    given = InteractionResponse(
        interaction_id="late-1", answer=EXPIRY_ANSWER, answered_by="alice", answered_at=datetime.now(UTC)
    )
    assert await wired.store.record_answer(
        wired.fake, given, "g", 60, continuation_horizon=3600, continuation_first_attempt_at_ms=1
    )
    kept = await wired.fake.hgetall(wired.store.state_key("late-1"))
    assert "response" not in kept
    with (
        bound_caller_identity("late", is_admin=True),
        pytest.raises(ConflictError, match=r"^Interaction already answered$"),
    ):
        await ops.answer_interaction("late-1", True)


@each_question
async def test_a_cancel_that_lost_its_claim_to_the_expiry_is_told_the_question_expired(
    wired: SimpleNamespace, sensitive: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _asked(wired, sensitive=sensitive)
    kill_park = ops.kill_park

    async def _after_the_expiry(*park: Any, **kill: Any) -> str:
        assert await reaper_module.reap_expired_parks_once() == 1
        return await kill_park(*park, **kill)

    monkeypatch.setattr(ops, "kill_park", _after_the_expiry)
    with bound_caller_identity("late", is_admin=True), pytest.raises(ConflictError, match=_EXPIRED):
        await ops.cancel_interaction("late-1")
