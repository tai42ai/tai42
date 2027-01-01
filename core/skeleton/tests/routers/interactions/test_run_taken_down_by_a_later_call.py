"""A question of a paused run a later call on the thread took down: every later act on it is told why.

The takedown prunes each pending question of the run and leaves its withdrawn mark, which the doors read until the
question's deadline; a run ended any other way leaves none, and its question is gone.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.interactions import PARK_COMPLETION_WITHDRAWN
from tai42_kit.interactions import park_drivers

from tai42_skeleton.interactions import delivery_ladder as delivery_ladder_module
from tai42_skeleton.interactions import kill as kill_module
from tai42_skeleton.interactions.store import InteractionStore
from tai42_skeleton.operations.model_call.pause.thread_wait import LATER_CALL_CAUSE
from tai42_skeleton.routers import interactions as router

from ..._http_responses import response_error
from ...interactions._neutral_driver import neutral_driver
from ._harness import _async_park, make_request

_RUN = "rd-later"
_WITHDRAWN = "ask q1 was withdrawn (a later call on the thread went on before the answer came)"
_UNAVAILABLE = "This question is no longer available."


@pytest.fixture
def run(wired: Any, fake_client_ctx: Any, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """The interactions store served to the kill, and the one driver holding each question of the run."""
    for module in (kill_module, delivery_ladder_module):
        monkeypatch.setattr(module, "client_ctx", fake_client_ctx)
        monkeypatch.setattr(module, "interactions_settings", lambda: wired.settings)
    monkeypatch.setattr(park_drivers, "_park_drivers", [])
    wired.driver = neutral_driver()
    return wired


async def _ask(run: SimpleNamespace, iid: str = "q1") -> None:
    request = _async_park(run.store, iid=iid).model_copy(update={"run_delivery_id": _RUN})
    await run.store.add(run.fake, request, idle_ttl=86400, ticket=f"T-{iid}", ticket_ttl=86400, run_delivery_id=_RUN)
    await run.driver.park(iid)


async def _a_later_call_goes_on() -> bool:
    return await kill_module.kill_run_if_pending(_RUN, reason=LATER_CALL_CAUSE, terminal=PARK_COMPLETION_WITHDRAWN)


async def _answer(iid: str) -> Any:
    return await router.answer(make_request("POST", path_params={"interaction_id": iid}, body=b'{"answer":"blue"}'))


async def _callback(iid: str) -> Any:
    return await router.callback(make_request("POST", path_params={"ticket": f"T-{iid}"}, body=b'{"answer":"blue"}'))


async def _cancel(iid: str) -> Any:
    return await router.cancel(make_request("POST", path_params={"interaction_id": iid}))


_DOORS = pytest.mark.parametrize("act", [_answer, _callback, _cancel], ids=["answer", "callback", "cancel"])


@pytest.mark.parametrize(
    ("act", "told"),
    [(_answer, _WITHDRAWN), (_callback, _UNAVAILABLE), (_cancel, _WITHDRAWN)],
    ids=["answer", "callback", "cancel"],
)
async def test_an_act_after_the_takedown_is_told_the_question_was_withdrawn(run, act, told):
    await _ask(run)
    assert await _a_later_call_goes_on() is True

    resp = await act("q1")

    assert (resp.status_code, response_error(resp)) == (409, told)


@pytest.mark.parametrize(
    ("act", "claim", "told"),
    [
        (_answer, "record_answer", _WITHDRAWN),
        (_callback, "record_answer", _UNAVAILABLE),
        (_cancel, "read_kill_target", _WITHDRAWN),
    ],
    ids=["answer", "callback", "cancel"],
)
async def test_an_act_the_takedown_overtakes_before_its_claim_is_told_so(run, monkeypatch, act, claim, told):
    await _ask(run)
    claims = getattr(InteractionStore, claim)

    async def overtaken(self: InteractionStore, *args: Any, **kwargs: Any) -> Any:
        monkeypatch.setattr(InteractionStore, claim, claims)
        assert await _a_later_call_goes_on() is True
        return await claims(self, *args, **kwargs)

    monkeypatch.setattr(InteractionStore, claim, overtaken)

    resp = await act("q1")

    assert (resp.status_code, response_error(resp)) == (409, told)


async def test_the_mark_stands_until_the_question_s_deadline(run):
    await _ask(run)
    await _a_later_call_goes_on()

    assert 3590_000 < await run.fake.pttl(run.store.withdrawn_key("q1")) <= 3600_000


@_DOORS
async def test_an_act_after_a_person_s_cancel_of_the_run_finds_no_question(run, act):
    await _ask(run)
    assert (await _cancel("q1")).status_code == 200

    resp = await act("q1")

    assert resp.status_code == 404
    assert await run.fake.exists(run.store.withdrawn_key("q1")) == 0
