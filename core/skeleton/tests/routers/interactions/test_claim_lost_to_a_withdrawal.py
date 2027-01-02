"""A claim lost at the answer door, the callback and the cancel door: the withdrawn refusal where a withdrawal won it,
a 404 where the state is gone since."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from tai42_contract.interactions import AnswerFormat, InteractionResponse

from tai42_skeleton.interactions.store import InteractionStore
from tai42_skeleton.routers import interactions as router

from ..._http_responses import response_error
from ._harness import _plain_request, _seed, make_request


def _withdrawn_first(interaction_id: str, cause: str) -> Any:
    """A claim that finds a withdrawal for ``cause`` landed on ``interaction_id`` between the door's read and it."""
    withdraw = InteractionStore.record_withdrawal

    async def claim(self: InteractionStore, r: Any, response: InteractionResponse, group_id: str, *a: Any, **k: Any):
        withdrawal = InteractionResponse(
            interaction_id=interaction_id, answer=None, answered_by="system:session", answered_at=datetime.now(UTC)
        )
        await withdraw(self, r, withdrawal, group_id, cause=cause)
        return False

    return claim


def _gone_first(interaction_id: str) -> Any:
    """A claim that finds ``interaction_id``'s state gone since the door's read."""

    async def claim(self: InteractionStore, r: Any, response: InteractionResponse, group_id: str, *a: Any, **k: Any):
        await r.delete(self.state_key(interaction_id))
        return False

    return claim


async def test_an_answer_whose_claim_a_withdrawal_won_is_refused_as_withdrawn(wired, monkeypatch):
    await wired.store.add(wired.fake, _plain_request(wired.store, AnswerFormat.TEXT), idle_ttl=86400)
    monkeypatch.setattr(InteractionStore, "record_answer", _withdrawn_first("p1", "stopped"))

    resp = await router.answer(make_request("POST", path_params={"interaction_id": "p1"}, body=b'{"answer":"hi"}'))

    assert resp.status_code == 409
    assert response_error(resp) == "ask p1 was withdrawn (stopped)"


async def test_a_callback_whose_claim_a_withdrawal_won_is_refused_as_withdrawn(wired, monkeypatch):
    iid = await _seed(wired)
    monkeypatch.setattr(InteractionStore, "record_answer", _withdrawn_first(iid, "stopped"))

    resp = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, body=b'{"ok":1}'))

    assert resp.status_code == 409
    assert response_error(resp) == "This question is no longer available."


async def test_a_cancel_whose_claim_a_withdrawal_won_is_refused_as_withdrawn(wired, monkeypatch):
    request = _plain_request(wired.store, AnswerFormat.TEXT).model_copy(update={"session": "s1"})
    await wired.store.add(wired.fake, request, idle_ttl=86400)
    monkeypatch.setattr(InteractionStore, "record_withdrawal", _withdrawn_first("p1", "stopped"))

    resp = await router.cancel(make_request("POST", path_params={"interaction_id": "p1"}))

    assert resp.status_code == 409
    assert response_error(resp) == "ask p1 was withdrawn (stopped)"


async def test_an_answer_whose_claim_found_the_state_gone_is_not_found(wired, monkeypatch):
    await wired.store.add(wired.fake, _plain_request(wired.store, AnswerFormat.TEXT), idle_ttl=86400)
    monkeypatch.setattr(InteractionStore, "record_answer", _gone_first("p1"))

    resp = await router.answer(make_request("POST", path_params={"interaction_id": "p1"}, body=b'{"answer":"hi"}'))

    assert resp.status_code == 404
    assert response_error(resp) == "Interaction not found"


async def test_a_callback_whose_claim_found_the_state_gone_is_not_found(wired, monkeypatch):
    iid = await _seed(wired)
    monkeypatch.setattr(InteractionStore, "record_answer", _gone_first(iid))

    resp = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, body=b'{"ok":1}'))

    assert resp.status_code == 404
    assert response_error(resp) == "not found"


async def test_a_cancel_whose_claim_found_the_state_gone_is_not_found(wired, monkeypatch):
    request = _plain_request(wired.store, AnswerFormat.TEXT).model_copy(update={"session": "s1"})
    await wired.store.add(wired.fake, request, idle_ttl=86400)
    monkeypatch.setattr(InteractionStore, "record_withdrawal", _gone_first("p1"))

    resp = await router.cancel(make_request("POST", path_params={"interaction_id": "p1"}))

    assert resp.status_code == 404
    assert response_error(resp) == "Interaction not found"
