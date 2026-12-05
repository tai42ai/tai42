"""A session's ask at the doors: a person's cancel withdraws it, and every later act meets the withdrawal."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from tai42_contract.interactions import InteractionRequest

from tai42_skeleton.interactions import withdrawal as withdrawal_module
from tai42_skeleton.interactions.continuation_dispatch import CANCEL_ANSWERED_BY
from tai42_skeleton.interactions.session_ask import SESSION_ANSWER_TOOL
from tai42_skeleton.routers import interactions as router

from ..._http_responses import response_data, response_error
from ._harness import _async_park, make_request


def _session_ask(store: Any, iid: str = "sa1") -> InteractionRequest:
    return _async_park(
        store,
        iid=iid,
        gid="sg",
        question="go on?",
        continuation_tool=SESSION_ANSWER_TOOL,
        on_expiry="resume",
        session="s-1",
    )


@pytest.fixture
def fired(wired: Any) -> list[tuple[str, str]]:
    """Each continuation the cancel fired: the ask and who resolved it."""
    fires: list[tuple[str, str]] = []

    async def fire(r: Any, store: Any, request: InteractionRequest, response: Any) -> None:
        fires.append((request.interaction_id, response.answered_by))

    settings = wired.settings
    wired.monkeypatch.setattr(withdrawal_module, "fire_continuation_after_claim", fire)
    wired.monkeypatch.setattr(withdrawal_module, "interactions_settings", lambda: settings)
    return fires


async def _cancelled(wired: Any) -> None:
    await wired.store.add(wired.fake, _session_ask(wired.store), idle_ttl=86400, ticket="TKT", ticket_ttl=3600)
    resp = await router.cancel(make_request("POST", path_params={"interaction_id": "sa1"}))
    assert resp.status_code == 200
    assert response_data(resp) == {"interaction_id": "sa1", "status": "cancelled"}


async def test_a_cancel_withdraws_a_session_ask_and_fires_its_continuation_with_the_cancel_provenance(
    wired: Any, fired: list[tuple[str, str]]
) -> None:
    await _cancelled(wired)

    state = await wired.store.get_state(wired.fake, "sa1")
    assert state is not None
    assert state.status == "withdrawn"
    assert state.withdrawn_cause == "cancelled"
    assert fired == [("sa1", CANCEL_ANSWERED_BY)]
    events = await wired.fake.xrange(wired.store.events_key)
    removed = [fields for _id, fields in events if fields["type"] == "interaction.removed"]
    assert removed[-1]["reason"] == "cancelled"


async def test_an_answer_after_the_cancel_meets_the_withdrawal(wired: Any, fired: list[tuple[str, str]]) -> None:
    await _cancelled(wired)

    resp = await router.answer(make_request("POST", path_params={"interaction_id": "sa1"}, body=b'{"answer":"x"}'))

    assert resp.status_code == 409
    assert response_error(resp) == "ask sa1 was withdrawn (cancelled)"


async def test_a_second_cancel_meets_the_withdrawal(wired: Any, fired: list[tuple[str, str]]) -> None:
    await _cancelled(wired)

    resp = await router.cancel(make_request("POST", path_params={"interaction_id": "sa1"}))

    assert resp.status_code == 409
    assert response_error(resp) == "ask sa1 was withdrawn (cancelled)"
    assert fired == [("sa1", CANCEL_ANSWERED_BY)]


async def test_a_callback_reply_after_the_cancel_meets_the_withdrawal(wired: Any, fired: list[tuple[str, str]]) -> None:
    await _cancelled(wired)

    resp = await router.callback(make_request("POST", path_params={"ticket": "TKT"}, body=b'{"answer": "x"}'))

    assert resp.status_code == 409
    assert response_error(resp) == "ask sa1 was withdrawn (cancelled)"


async def test_every_act_on_a_session_ask_withdrawn_before_its_persist_meets_the_withdrawal(wired: Any) -> None:
    until_ms = int((datetime.now(UTC) + timedelta(hours=1)).timestamp() * 1000)
    assert await wired.store.mark_withdrawn_before_persist(wired.fake, "sa1", "stopped", until_ms=until_ms)
    react_body = b'{"event": {"kind": "submitted"}, "values": {}}'

    withdrawn, missing = ("sa1", 409, "ask sa1 was withdrawn (stopped)"), ("ghost", 404, "Interaction not found")
    for iid, status, error in (withdrawn, missing):
        path = {"interaction_id": iid}
        for resp in (
            await router.answer(make_request("POST", path_params=path, body=b'{"answer":"x"}')),
            await router.react(make_request("POST", path_params=path, body=react_body)),
            await router.cancel(make_request("POST", path_params=path)),
        ):
            assert resp.status_code == status
            assert response_error(resp) == error


async def test_a_session_ask_answered_first_is_not_withdrawn_by_a_cancel(
    wired: Any, fired: list[tuple[str, str]]
) -> None:
    await wired.store.add(wired.fake, _session_ask(wired.store), idle_ttl=86400)
    wired.monkeypatch.setattr(
        "tai42_skeleton.operations.interactions.fire_continuation_after_claim", lambda *args: _none()
    )
    answered = await router.answer(make_request("POST", path_params={"interaction_id": "sa1"}, body=b'{"answer":"x"}'))
    assert answered.status_code == 200

    resp = await router.cancel(make_request("POST", path_params={"interaction_id": "sa1"}))

    assert resp.status_code == 409
    assert fired == []


async def _none() -> None:
    return None
