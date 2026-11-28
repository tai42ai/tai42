"""Branch coverage for ``InteractionStore``: the bytes-decoding normalizer, the
shared-TTL extend on a second question in a group, a multi-question group that
stays pending after one answer, the WATCH-conflict retry, missing state, the
kill target read off a continuation-due record, and the kill-due record's
continuation fields read back by its redelivery claim.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from redis.exceptions import WatchError
from tai42_contract.interactions import (
    AnswerFormat,
    InteractionRequest,
    InteractionResponse,
)
from tai42_contract.states import StateContext, SubjectCandidates

from tai42_skeleton.interactions import InteractionStore
from tai42_skeleton.interactions import store as store_module
from tai42_skeleton.interactions.store import KillDue

# The context an async park captured: a subject, a thread and an actor.
_PARK_CONTEXT = StateContext(
    door="api:conversations-messages",
    candidates=SubjectCandidates(target_kind="agent", target_name="a", by_kind={"person": "pA"}),
    thread="thread-1",
    actor="alice",
)


def _request(interaction_id: str, group_id: str, store: InteractionStore) -> InteractionRequest:
    now = datetime.now(UTC)
    return InteractionRequest(
        interaction_id=interaction_id,
        group_id=group_id,
        question="proceed?",
        answer_format=AnswerFormat.TEXT,
        reply_to=store.reply_key(interaction_id),
        created_at=now,
        timeout_at=now + timedelta(seconds=60),
    )


def _async_request(interaction_id: str, group_id: str, store: InteractionStore) -> InteractionRequest:
    now = datetime.now(UTC)
    expiry = now + timedelta(hours=1)
    return InteractionRequest(
        interaction_id=interaction_id,
        group_id=group_id,
        question="proceed?",
        answer_format=AnswerFormat.TEXT,
        reply_to=store.reply_key(interaction_id),
        created_at=now,
        timeout_at=expiry,
        mode="async",
        continuation_tool="resume_tool",
        continuation_identity="svc-key",
        continuation_state_context=_PARK_CONTEXT,
        expiry_at=expiry,
        run_delivery_id="rd-1",
    )


def _response(interaction_id: str) -> InteractionResponse:
    return InteractionResponse(
        interaction_id=interaction_id,
        answer="ok",
        answered_by="tester",
        answered_at=datetime.now(UTC),
    )


def test_as_str_normalizes_bytes_and_passthrough():
    assert store_module.as_str(b"hello") == "hello"
    assert store_module.as_str(bytearray(b"hi")) == "hi"
    assert store_module.as_str("plain") == "plain"
    assert store_module.as_str(None) is None


async def test_get_state_returns_none_when_missing(fake_redis):
    store = InteractionStore("t:")
    assert await store.get_state(fake_redis, "ghost") is None


async def test_second_question_in_group_keeps_both_states_and_extends_shared_ttl(fake_redis):
    store = InteractionStore("t:")
    await store.add(fake_redis, _request("i1", "g", store), idle_ttl=100)
    # A second add to the same group leaves the first question's state intact and
    # set-or-extends the shared group stream + count_key TTL (extend-only, never
    # shrinks below any live state's own TTL).
    await store.add(fake_redis, _request("i2", "g", store), idle_ttl=100)

    assert (await store.get_state(fake_redis, "i1")) is not None
    assert (await store.get_state(fake_redis, "i2")) is not None
    count_ttl = fake_redis._ttls[store.count_key("g")]
    assert count_ttl >= fake_redis._ttls[store.state_key("i1")]
    assert count_ttl >= fake_redis._ttls[store.state_key("i2")]


async def test_add_tolerates_preexisting_malformed_group_stream_entry(fake_redis):
    store = InteractionStore("t:")
    # A pre-existing group-stream entry carrying no interaction_id (a malformed
    # write) is inert to ``add``: it persists the new question without reading or
    # choking on the group's prior stream entries.
    fake_redis._streams.setdefault(store.group_key("g"), []).append(("0-0", {"junk": "x"}))

    await store.add(fake_redis, _request("i1", "g", store), idle_ttl=100)

    assert (await store.get_state(fake_redis, "i1")) is not None


async def test_group_stays_pending_after_one_of_two_answers(fake_redis):
    store = InteractionStore("t:")
    await store.add(fake_redis, _request("i1", "g", store), idle_ttl=100)
    await store.add(fake_redis, _request("i2", "g", store), idle_ttl=100)

    assert await store.record_answer(fake_redis, _response("i1"), "g", reply_ttl=60) is True

    # One question remains open, so the group is not dropped from the pending
    # index and its count survives (decremented, not deleted).
    assert "g" in fake_redis._zsets[store.pending_key]
    assert fake_redis._strings[store.count_key("g")] == "1"


async def test_record_answer_retries_on_watch_conflict(fake_redis):
    store = InteractionStore("t:")
    await store.add(fake_redis, _request("i1", "g", store), idle_ttl=100)

    real_pipeline = fake_redis.pipeline
    state = {"raised": False}

    class _WatchOnce:
        def __init__(self, inner):
            self._inner = inner

        async def __aenter__(self):
            await self._inner.__aenter__()
            return self

        async def __aexit__(self, *exc):
            return await self._inner.__aexit__(*exc)

        async def watch(self, *keys):
            if not state["raised"]:
                state["raised"] = True
                raise WatchError()
            return await self._inner.watch(*keys)

        def __getattr__(self, name):
            return getattr(self._inner, name)

    fake_redis.pipeline = lambda: _WatchOnce(real_pipeline())

    assert await store.record_answer(fake_redis, _response("i1"), "g", reply_ttl=60) is True
    assert state["raised"] is True
    answered = await store.get_state(fake_redis, "i1")
    assert answered is not None
    assert answered.status == "answered"


async def test_record_answer_on_missing_interaction_returns_false(fake_redis):
    store = InteractionStore("t:")
    assert await store.record_answer(fake_redis, _response("ghost"), "g", reply_ttl=60) is False


async def test_kill_target_off_the_state_hash_carries_the_parks_continuation(fake_redis):
    store = InteractionStore("t:")
    await store.add(
        fake_redis,
        _async_request("s1", "g", store),
        idle_ttl=3600,
        continuation_fingerprint="fp-1",
        run_delivery_id="rd-1",
    )

    target = await store.read_kill_target(fake_redis, "s1")

    assert target is not None
    assert target.kind == "park"
    assert target.identity == "svc-key"
    assert target.fingerprint == "fp-1"
    assert target.state_context == _PARK_CONTEXT


async def test_kill_target_off_the_continuation_due_record_carries_the_parks_continuation(fake_redis):
    store = InteractionStore("t:")
    await store.add(
        fake_redis,
        _async_request("i1", "g", store),
        idle_ttl=3600,
        continuation_fingerprint="fp-1",
        run_delivery_id="rd-1",
    )
    now_ms = int(datetime.now(UTC).timestamp() * 1000)
    assert await store.record_answer(
        fake_redis,
        _response("i1"),
        "g",
        reply_ttl=60,
        continuation_due_ttl=3600,
        continuation_first_attempt_at_ms=now_ms + 10_000,
    )
    # The state hash aged out; only the continuation-due record stands.
    await fake_redis.delete(store.state_key("i1"))

    target = await store.read_kill_target(fake_redis, "i1")

    assert target is not None
    assert target.kind == "running"
    assert target.identity == "svc-key"
    assert target.fingerprint == "fp-1"
    assert target.state_context == _PARK_CONTEXT


async def test_kill_due_record_keeps_the_parks_continuation_for_its_redelivery(fake_redis):
    store = InteractionStore("t:")
    await store.add(fake_redis, _async_request("k1", "g", store), idle_ttl=3600, run_delivery_id="rd-1")
    now = datetime.now(UTC)
    now_ms = int(now.timestamp() * 1000)
    assert (
        await store.enqueue_kill(
            fake_redis,
            "k1",
            "g",
            delivery=None,
            run_delivery_id="rd-1",
            subjects=None,
            chain_keys=[],
            reason="cancelled",
            kill_due_ttl=3600,
            first_attempt_at_ms=now_ms,
            deadline_ms=now_ms + 3_600_000,
            continuation_tool="resume_tool",
            identity="svc-key",
            fingerprint="fp-1",
            state_context=_PARK_CONTEXT,
        )
        == "pruned"
    )

    due = await store.claim_kill_retry(fake_redis, "k1", now, 1000, 60000)

    assert isinstance(due, KillDue)
    assert due.identity == "svc-key"
    assert due.fingerprint == "fp-1"
    assert due.state_context == _PARK_CONTEXT
