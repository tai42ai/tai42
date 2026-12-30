"""A waiting question its model refuses stops alone: every other is listed, and it is named, explained and cancelled."""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest
from tai42_contract.interactions import AnswerFormat, InteractionRequest
from tai42_contract.states import StateContext, SubjectCandidates

from tai42_skeleton.interactions.store.address import AskAddress
from tai42_skeleton.operations import interactions as ops

from .._fakes.caller_identity import deployment_caller
from .._interactions_store import configure_interactions_store
from ._continuation_support import make_wired

_ABOUT = SubjectCandidates(target_kind="tool", target_name="resume_tool", by_kind={"person": "p1"})
_REFUSED_CONTEXT = {"no_such_field": 1}


@pytest.fixture(autouse=True)
def _deployment(monkeypatch) -> Iterator[None]:
    configure_interactions_store(monkeypatch)
    with deployment_caller():
        yield


@pytest.fixture
def wired(monkeypatch, fake_redis, fake_client_ctx):
    return make_wired(monkeypatch, fake_redis, fake_client_ctx)


async def _add(wired, iid: str, *, gid: str = "g", session: str | None = None, run: str | None = None) -> None:
    now = datetime.now(UTC)
    expiry = now + timedelta(hours=1)
    request = InteractionRequest(
        interaction_id=iid,
        group_id=gid,
        question="proceed?",
        answer_format=AnswerFormat.TEXT,
        reply_to=wired.store.reply_key(iid),
        created_at=now,
        timeout_at=expiry,
        mode="async",
        continuation_tool="resume_tool",
        continuation_identity="svc-key",
        continuation_state_context=StateContext(
            door="hook", candidates=_ABOUT, thread=None, actor=None, turn_id="turn-1"
        ),
        expiry_at=expiry,
        session=session,
    )
    await wired.store.add(wired.fake, request, idle_ttl=86400, continuation_fingerprint="fp", run_delivery_id=run)


async def _make_unreadable(wired, iid: str, gid: str = "g") -> None:
    """Store ``iid`` with a context its model refuses, in every copy the store keeps of it."""
    key = wired.store.state_key(iid)
    raw = json.loads(await wired.fake.hget(key, "request"))
    raw["continuation_state_context"] = _REFUSED_CONTEXT
    await wired.fake.hset(key, "request", json.dumps(raw))
    await wired.fake.hset(key, "continuation_state_context", json.dumps(_REFUSED_CONTEXT))
    for _entry_id, fields in await wired.fake.xrange(wired.store.group_key(gid)):
        if fields["interaction_id"] == iid:
            fields["request"] = json.dumps(raw)


@pytest.fixture
async def beside_good(wired):
    """A question that cannot be read between two that can, all about one person."""
    for iid in ("before", "bad", "after"):
        await _add(wired, iid, run=f"run-{iid}")
    await _make_unreadable(wired, "bad")
    return wired


@pytest.mark.parametrize("list_door", [ops.list_interactions, ops.list_pending_interactions])
async def test_each_list_serves_the_others_and_says_which_it_cannot_read_and_why(
    beside_good, list_door, caplog
) -> None:
    listed = await list_door()
    assert {item["interaction_id"] for item in listed["items"]} == {"before", "after"}
    [unreadable] = listed["unreadable"]
    assert (unreadable["interaction_id"], unreadable["group_id"]) == ("bad", "g")
    assert "no_such_field" in unreadable["error"]
    assert "bad" in caplog.text


async def test_a_caller_is_told_only_of_the_asks_it_reads(beside_good) -> None:
    def _none(_address: AskAddress) -> bool:
        return False

    listed = await beside_good.store.list_pending(beside_good.fake, now=datetime.now(UTC), readable=_none)
    assert listed == ([], [])


async def test_a_person_s_other_parked_entries_are_still_read(beside_good, caplog) -> None:
    with caplog.at_level(logging.ERROR):
        entries = await beside_good.store.list_parked_for(beside_good.fake, _ABOUT)
    assert {entry["id"] for entry in entries} == {"before", "after"}
    assert "bad" in caplog.text


@pytest.mark.parametrize("run", ["run-1", None])
async def test_it_is_cancelled_by_its_id(wired, run, caplog) -> None:
    await _add(wired, "bad", run=run)
    await _make_unreadable(wired, "bad")
    assert await ops.cancel_interaction("bad") == {"interaction_id": "bad", "status": "cancelled"}
    assert await wired.fake.hgetall(wired.store.state_key("bad")) == {}
    listed = await ops.list_interactions()
    assert (listed["items"], listed["unreadable"]) == ([], [])


async def test_the_kill_of_it_keeps_all_but_the_context_it_cannot_read(beside_good, caplog) -> None:
    target = await beside_good.store.read_kill_target(beside_good.fake, "bad")
    assert target is not None
    assert (target.kind, target.continuation_tool, target.run_delivery_id) == ("park", "resume_tool", "run-bad")
    assert target.subjects is not None
    assert target.state_context is None
    assert "bad" in caplog.text


async def test_a_session_s_is_withdrawn_too(wired, caplog) -> None:
    await _add(wired, "bad", session="s-1")
    await _make_unreadable(wired, "bad")
    assert await ops.cancel_interaction("bad") == {"interaction_id": "bad", "status": "cancelled"}
    assert await wired.fake.hgetall(wired.store.state_key("bad")) == {}
    assert await wired.store.withdrawn_mark(wired.fake, "bad") == "cancelled"
    assert await wired.store._record_present(wired.fake, wired.store.continuation_due_key("bad"))
    assert "bad" in caplog.text
