"""The claim of a ticketed question's answer: every way it ends, and the inbound ladder over it in-process."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.channels import AnswerClaim, AnswerClaimOutcome, Correlation, InboundAnswerOutcome, InboundBridge
from tai42_contract.interactions import (
    AnswerFormat,
    FormReactionClosedError,
    FormReactionHandlerError,
    InteractionRequest,
    InteractionResponse,
)

from tai42_skeleton.channels import inbound
from tai42_skeleton.conversations import cache as conversations_cache
from tai42_skeleton.conversations.drawn_replies import DrawnReplies
from tai42_skeleton.hooks import manager_reach
from tai42_skeleton.interactions import callback_claim, reaction, reaction_failed
from tai42_skeleton.interactions.caller_ask import CALLER_ASK_RESOLUTION_REFUSED
from tai42_skeleton.interactions.cancel_response import ask_withdrawn_text
from tai42_skeleton.interactions.expiry import EXPIRY_ANSWERED_BY

from .._deployment_settings import set_public_base_url
from .._fakes.hooks_manager import RecordingHooksManager
from .._interactions_store import configure_interactions_store
from ._continuation_support import make_wired

_FORM = {
    "schema": {"type": "object", "properties": {"slot": {"type": "string", "enum": ["9am", "10am"]}}},
    "reactions": {"submitted": True, "choices": ["slot"]},
}


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch, fake_redis: Any, fake_client_ctx: Any) -> SimpleNamespace:
    configure_interactions_store(monkeypatch)
    set_public_base_url(monkeypatch, "https://host.example")
    wired = make_wired(monkeypatch, fake_redis, fake_client_ctx)
    for module in (reaction, reaction_failed):
        monkeypatch.setattr(module, "client_ctx", fake_client_ctx)
        monkeypatch.setattr(module, "interactions_settings", lambda: wired.settings)
    return wired


async def _ask(wired: SimpleNamespace, fmt: AnswerFormat = AnswerFormat.TEXT, **overrides: Any) -> None:
    """The question ``q``, its ticket ``TKT``."""
    now = datetime.now(UTC)
    fields: dict[str, Any] = {
        "interaction_id": "q",
        "group_id": "g",
        "question": "?",
        "answer_format": fmt,
        "reply_to": wired.store.reply_key("q"),
        "created_at": now,
        "timeout_at": now + timedelta(seconds=60),
        **overrides,
    }
    request = InteractionRequest(**fields)
    await wired.store.add(wired.fake, request, idle_ttl=86400, ticket="TKT", ticket_ttl=60, to=request.to)


async def _reacting_form(wired: SimpleNamespace) -> None:
    await _ask(
        wired,
        AnswerFormat.FORM,
        format_payload=_FORM,
        reaction_tool="react_tool",
        continuation_tool="resume_tool",
        continuation_identity="svc-key",
        mode="async",
        expiry_at=datetime.now(UTC) + timedelta(seconds=60),
    )


async def _claim(answer: Any = "yes", **beside: Any) -> AnswerClaim:
    resolved = await callback_claim.resolve_claim("TKT")
    assert resolved is not None
    given = {"params": None, "medium_message_id": None, "reply_to_medium_message_id": None, "replies": DrawnReplies()}
    return await callback_claim.claim_typed_answer(*resolved, answer, ticket="TKT", **{**given, **beside})


async def _ends(wired: SimpleNamespace, answered_by: str = "alice") -> None:
    """Another door ends ``q`` with an answer, or its expiry."""
    response = InteractionResponse(
        interaction_id="q", answer="first", answered_by=answered_by, answered_at=datetime.now(UTC)
    )
    assert await wired.store.record_answer(wired.fake, response, "g", 60)


async def _withdrawn(wired: SimpleNamespace) -> None:
    response = InteractionResponse(interaction_id="q", answer=None, answered_by="s", answered_at=datetime.now(UTC))
    assert await wired.store.record_withdrawal(wired.fake, response, "g", cause="stopped")


# -- the ticket ----------------------------------------------------------------------------------


async def test_a_ticket_names_its_question_and_the_state_held_of_it(wired):
    assert await callback_claim.resolve_claim("TKT") is None

    await _ask(wired)
    assert await callback_claim.resolve_claim("TKT") == ("q", await wired.store.get_state(wired.fake, "q"))

    await wired.store.prune_pending(wired.fake, "q", "g")
    assert await callback_claim.resolve_claim("TKT") == ("q", None)


async def test_without_a_store_every_ticket_is_one_of_nothing(wired, monkeypatch):
    await _ask(wired)
    monkeypatch.setattr(callback_claim, "interactions_store_configured", lambda: False)

    assert await callback_claim.resolve_claim("TKT") is None


# -- how a claim ends ----------------------------------------------------------------------------


async def test_a_won_claim_records_the_answer_with_what_came_beside_it(wired):
    await _ask(wired)

    claim = await _claim(params={"reply_id": "r-1"}, medium_message_id="m-2", reply_to_medium_message_id="m-1")

    assert claim == AnswerClaim(AnswerClaimOutcome.ANSWERED)
    state = await wired.store.get_state(wired.fake, "q")
    assert state.status == "answered"
    assert state.response.answer == "yes"
    assert state.response.params == {"reply_id": "r-1"}
    assert state.response.medium_message_id == "m-2"
    assert state.response.reply_to_medium_message_id == "m-1"


async def test_a_won_claim_keeps_the_ticket_for_a_late_retry(wired):
    await _ask(wired)
    assert (await _claim()).outcome is AnswerClaimOutcome.ANSWERED

    wired.fake.advance(3600)

    assert await _claim("again") == AnswerClaim(AnswerClaimOutcome.ALREADY_ANSWERED)


async def test_a_question_another_door_answered_is_already_answered(wired):
    await _ask(wired)
    await _ends(wired)

    assert await _claim() == AnswerClaim(AnswerClaimOutcome.ALREADY_ANSWERED)


async def test_a_claim_lost_after_its_state_was_read_is_told_how_the_question_ended(wired):
    await _ask(wired)
    resolved = await callback_claim.resolve_claim("TKT")
    assert resolved is not None
    await _ends(wired)

    claim = await callback_claim.claim_typed_answer(
        *resolved,
        "yes",
        ticket="TKT",
        params=None,
        medium_message_id=None,
        reply_to_medium_message_id=None,
        replies=DrawnReplies(),
    )

    assert claim == AnswerClaim(AnswerClaimOutcome.ALREADY_ANSWERED)
    state = await wired.store.get_state(wired.fake, "q")
    assert state.response.answer == "first"


async def test_an_expired_question_is_gone(wired):
    await _ask(wired)
    await _ends(wired, answered_by=EXPIRY_ANSWERED_BY)

    assert await _claim() == AnswerClaim(AnswerClaimOutcome.GONE)


_WITHDRAWN = AnswerClaim(AnswerClaimOutcome.WITHDRAWN, reason="This question is no longer available.")


async def test_a_question_no_state_is_held_of_is_gone_or_withdrawn_as_its_mark_says(wired):
    await _ask(wired)
    await wired.store.prune_pending(wired.fake, "q", "g")
    assert await _claim() == AnswerClaim(AnswerClaimOutcome.GONE)

    await wired.fake.set(wired.store.withdrawn_key("q"), "stopped")
    assert await _claim() == _WITHDRAWN


async def test_a_withdrawn_question_logs_its_cause_and_does_not_tell_it(wired, caplog):
    await _ask(wired)
    await _withdrawn(wired)

    with caplog.at_level(logging.INFO, logger=callback_claim.logger.name):
        assert await _claim() == _WITHDRAWN
    assert ask_withdrawn_text("q", "stopped") in caplog.text


async def test_a_caller_ask_is_never_answered_with_a_ticket(wired):
    await _ask(
        wired,
        to="caller",
        mode="async",
        continuation_tool="resume_tool",
        continuation_identity="svc-key",
        expiry_at=datetime.now(UTC) + timedelta(seconds=60),
    )

    assert await _claim() == AnswerClaim(AnswerClaimOutcome.CALLER_ASK, reason=CALLER_ASK_RESOLUTION_REFUSED)


async def test_an_answer_that_does_not_fit_is_refused_naming_its_field(wired):
    await _ask(wired, AnswerFormat.FORM, format_payload={"schema": _FORM["schema"]})

    claim = await _claim({"slot": "noon"})

    assert claim.outcome is AnswerClaimOutcome.REFUSED
    assert claim.field == "slot"
    assert claim.reason
    assert claim.retry_in_place is True
    assert (await wired.store.get_state(wired.fake, "q")).status == "pending"


async def test_an_answer_the_store_cannot_hold_is_refused(wired):
    await _ask(wired, AnswerFormat.EXTERNAL, format_payload={"url": "https://ext.example/resource"})

    claim = await _claim({"x": float("nan")})

    assert claim.outcome is AnswerClaimOutcome.REFUSED
    assert claim.reason
    assert (await wired.store.get_state(wired.fake, "q")).status == "pending"


def _submit_check(monkeypatch: pytest.MonkeyPatch, *, returns: dict | None = None, raises: Exception | None = None):
    async def _run(**kwargs):
        if raises is not None:
            raise raises
        return returns

    monkeypatch.setattr(reaction, "_run_reaction", _run)


async def test_the_submit_check_s_errors_refuse_the_answer_field_by_field(wired, monkeypatch):
    _submit_check(monkeypatch, returns={"errors": {"slot": "taken"}})
    await _reacting_form(wired)

    claim = await _claim({"slot": "9am"})

    assert claim.outcome is AnswerClaimOutcome.REFUSED
    assert claim.errors == {"slot": "taken"}
    assert claim.retry_in_place is True


async def test_a_submit_check_that_fails_is_the_handler_s_failure(wired, monkeypatch):
    _submit_check(monkeypatch, raises=FormReactionHandlerError("the handler failed"))
    await _reacting_form(wired)

    assert await _claim({"slot": "9am"}) == AnswerClaim(
        AnswerClaimOutcome.HANDLER_FAILED, reason="Submission failed, please try again."
    )
    assert (await wired.store.get_state(wired.fake, "q")).status == "pending"


async def test_a_pending_form_closed_to_reactions_is_closed(wired, monkeypatch):
    async def _closed(*_args):
        raise FormReactionClosedError("interaction is not a reacting form")

    monkeypatch.setattr(callback_claim, "enforce_submitted_check", _closed)
    await _reacting_form(wired)

    closed = AnswerClaim(AnswerClaimOutcome.CLOSED, reason="This question is no longer available.")
    assert await _claim({"slot": "9am"}) == closed


@pytest.mark.parametrize(("reply", "answer"), [('{"n": 1}', {"n": 1}), ("plain words", "plain words")])
async def test_a_free_question_s_reply_text_is_read_as_the_answer_it_gives(wired, reply, answer):
    await _ask(wired, AnswerFormat.FREE, session="s-1")

    assert await _claim(reply) == AnswerClaim(AnswerClaimOutcome.ANSWERED)

    state = await wired.store.get_state(wired.fake, "q")
    assert state.response.answer == answer


# -- the ladder over the real claim ----------------------------------------------------------------


class _Correlations:
    def __init__(self) -> None:
        self.entry: Correlation | None = Correlation(
            callback_url="https://host.example/api/interactions/callback/TKT",
            interaction_id="q",
            ttl_deadline=datetime.now(UTC) + timedelta(minutes=5),
        )

    async def set_correlation(self, key: str, entry: Correlation, *, ttl_seconds: int) -> bool:
        raise NotImplementedError

    async def get_correlation(self, key: str) -> Correlation | None:
        return self.entry

    async def release_correlation(self, key: str) -> None:
        self.entry = None


@pytest.fixture
def bridged(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The texts the conversation took as fresh turns."""
    texts: list[str] = []

    async def _accept(channel, our_identity, client_address, cap_key, text, *args, **kwargs):
        texts.append(text)
        return "turn-1"

    stand_in = SimpleNamespace(
        conversations=SimpleNamespace(accept=_accept), channels=SimpleNamespace(get=lambda channel_id: object())
    )
    monkeypatch.setattr(inbound, "tai42_app", stand_in)
    return texts


async def _reply(store: _Correlations, answer: Any = "yes") -> InboundAnswerOutcome:
    bridge = InboundBridge(
        channel_id="fakechan",
        our_identity="op-1",
        client_address="addr-1",
        cap_key="addr-1",
        provider_message_id="p-1",
        medium_message_id="m-1",
        reply_to_medium_message_id=None,
        bridge_text=str(answer),
    )
    result = await inbound.handle_inbound_answer(
        channel_id="fakechan", correlation_key="k", answer=answer, store=store, bridge=bridge
    )
    return result.outcome


async def test_a_reply_is_recorded_in_process(wired, bridged):
    await _ask(wired)
    store = _Correlations()

    assert await _reply(store) is InboundAnswerOutcome.FORWARDED

    assert store.entry is None
    assert bridged == []
    state = await wired.store.get_state(wired.fake, "q")
    assert (state.response.answer, state.response.medium_message_id) == ("yes", "m-1")


async def test_a_reply_to_a_question_answered_elsewhere_enters_the_conversation(wired, bridged):
    await _ask(wired)
    await _ends(wired)
    store = _Correlations()

    assert await _reply(store, "my late reply") is InboundAnswerOutcome.BRIDGED

    assert store.entry is None
    assert bridged == ["my late reply"]
    state = await wired.store.get_state(wired.fake, "q")
    assert state.response.answer == "first"


async def test_a_refused_reply_s_notice_goes_on_the_route_the_question_went_on(wired, bridged, monkeypatch):
    sent: list[tuple[str, str | None, str | None]] = []

    async def _route(name):
        return SimpleNamespace(our_identity=f"account-of-{name}")

    async def _notice(channel, channel_id, notification, *, route_name=None):
        sent.append((channel_id, route_name, notification.sender_identity))

    monkeypatch.setattr(inbound, "send_participant_notice", _notice)
    monkeypatch.setattr(conversations_cache, "get_conversations_manager", lambda: SimpleNamespace(get_route=_route))
    monkeypatch.setattr(manager_reach, "_hooks_manager_reader", RecordingHooksManager)
    await _ask(wired, AnswerFormat.CONFIRM, channel="fakechan", sender_identity="op-1", route_name="line-a")
    store = _Correlations()

    assert await _reply(store, "perhaps") is InboundAnswerOutcome.RETRY_KEPT

    assert store.entry is not None
    assert bridged == []
    assert sent == [("fakechan", "line-a", "account-of-line-a")]
