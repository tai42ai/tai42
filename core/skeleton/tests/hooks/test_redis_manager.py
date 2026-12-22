"""``RedisHooksManager`` register / list / unregister against the faked redis
hash + pipeline seam.
"""

from __future__ import annotations

import pytest
from tai42_contract.hooks import HookParams
from tai42_contract.template import TemplatedText
from tai42_kit.clients.testing import client_ctx_yielding

from tai42_skeleton.hooks.managers import redis_hooks_manager as redis_module
from tai42_skeleton.hooks.managers.redis_hooks_manager import RedisHooksManager
from tai42_skeleton.hooks.runs.models import ReplayClaim
from tai42_skeleton.hooks.settings import HooksSettings

from .conftest import replay_claim_status


def _manager(monkeypatch, fake) -> RedisHooksManager:
    monkeypatch.setattr(redis_module, "client_ctx", client_ctx_yielding(fake))
    return RedisHooksManager(HooksSettings())


@pytest.mark.usefixtures("process_app_bound")
async def test_register_writes_hook_and_topic_map(monkeypatch, fake_redis):
    manager = _manager(monkeypatch, fake_redis)
    assert (
        await manager.register(
            HookParams(
                owner="k-fire",
                name="h1",
                topic="events",
                target_kind="tool",
                target_name="forward",
                runs_as="k-fire",
                runs_as_fingerprint="fp-fire",
                condition=TemplatedText(content=".ok"),
            )
        )
        is True
    )

    by_topic = await manager.list_hooks_by_topic("events")
    assert by_topic["h1"].target_name == "forward"
    assert await manager.list_hooks_by_topic("empty") == {}


@pytest.mark.usefixtures("process_app_bound")
async def test_register_rejects_invalid_jq(monkeypatch, fake_redis):
    import pytest

    manager = _manager(monkeypatch, fake_redis)
    with pytest.raises(ValueError, match="condition is refused"):
        await manager.register(
            HookParams(
                owner="k-fire",
                name="bad",
                topic="t",
                target_kind="tool",
                target_name="noop",
                runs_as="k-fire",
                runs_as_fingerprint="fp-fire",
                condition=TemplatedText(content="( not jq"),
            )
        )


async def test_list_hooks_aggregates_across_topics(monkeypatch, fake_redis):
    manager = _manager(monkeypatch, fake_redis)
    await manager.register(
        HookParams(
            owner="k-fire",
            name="a",
            topic="t1",
            target_kind="tool",
            target_name="x",
            runs_as="k-fire",
            runs_as_fingerprint="fp-fire",
        )
    )
    await manager.register(
        HookParams(
            owner="k-fire",
            name="b",
            topic="t2",
            target_kind="tool",
            target_name="y",
            runs_as="k-fire",
            runs_as_fingerprint="fp-fire",
        )
    )

    listed = await manager.list_hooks()
    assert set(listed.keys()) == {"a", "b"}
    assert listed["a"].topic == "t1"
    assert listed["b"].topic == "t2"


async def test_the_hook_listings_are_ordered_by_name(monkeypatch, fake_redis):
    manager = _manager(monkeypatch, fake_redis)
    for name, topic in (("b", "t1"), ("d", "t1"), ("c", "t2"), ("a", "t1")):
        await manager.register(
            HookParams(
                owner="k-fire",
                name=name,
                topic=topic,
                target_kind="tool",
                target_name="x",
                runs_as="k-fire",
                runs_as_fingerprint="fp-fire",
            )
        )

    assert list(await manager.list_hooks()) == ["a", "b", "c", "d"]
    assert list(await manager.list_hooks_by_topic("t1")) == ["a", "b", "d"]


async def test_list_hooks_empty_when_no_map(monkeypatch, fake_redis):
    manager = _manager(monkeypatch, fake_redis)
    assert await manager.list_hooks() == {}


async def test_unregister_removes_hook_and_returns_true(monkeypatch, fake_redis):
    manager = _manager(monkeypatch, fake_redis)
    await manager.register(
        HookParams(
            owner="k-fire",
            name="h1",
            topic="events",
            target_kind="tool",
            target_name="forward",
            runs_as="k-fire",
            runs_as_fingerprint="fp-fire",
        )
    )

    assert await manager.unregister("h1") is True
    assert await manager.list_hooks() == {}
    assert await manager.list_hooks_by_topic("events") == {}


async def test_unregister_unknown_returns_false(monkeypatch, fake_redis):
    manager = _manager(monkeypatch, fake_redis)
    assert await manager.unregister("nope") is False


async def test_reregister_under_new_topic_moves_hook(hook_runs, lua_redis, make_app):
    # Re-registering the same name under a new topic must drop the old topic's
    # entry: the old topic fires nothing, the new topic fires the hook, and
    # unregister still works afterwards.
    app = make_app()
    manager = hook_runs.use(RedisHooksManager(HooksSettings()))
    await manager.register(
        HookParams(
            owner="k-fire",
            name="mv",
            topic="topic-a",
            target_kind="tool",
            target_name="mv_tool",
            runs_as="k-fire",
            runs_as_fingerprint="fp-fire",
        )
    )
    await manager.register(
        HookParams(
            owner="k-fire",
            name="mv",
            topic="topic-b",
            target_kind="tool",
            target_name="mv_tool",
            runs_as="k-fire",
            runs_as_fingerprint="fp-fire",
        )
    )

    await manager.on_event("topic-a", {})
    await hook_runs.drain()
    assert app.tools.runs == []

    await manager.on_event("topic-b", {})
    await hook_runs.drain()
    assert app.tools.runs == [("mv_tool", {})]

    assert await manager.unregister("mv") is True
    assert await manager.list_hooks() == {}
    assert await manager.list_hooks_by_topic("topic-b") == {}


async def test_register_funnels_through_single_eval_leaving_one_topic_entry(monkeypatch, fake_redis):
    # The fake's ``eval`` runs each Lua script synchronously to completion, so this
    # does NOT interleave two registers — real atomicity is Redis's single-threaded
    # Lua guarantee, not exercised here. What this verifies: each register funnels
    # the move through a SINGLE ``eval`` call, and after two moves of the SAME name
    # the end-state invariant holds — the name lives under exactly one topic hash
    # and the name->topic map agrees with it.
    import asyncio

    manager = _manager(monkeypatch, fake_redis)

    # Count eval calls to confirm each register performs its move as one eval.
    eval_calls = 0
    real_eval = fake_redis.eval

    async def counting_eval(*args, **kwargs):
        nonlocal eval_calls
        eval_calls += 1
        return await real_eval(*args, **kwargs)

    monkeypatch.setattr(fake_redis, "eval", counting_eval)

    await manager.register(
        HookParams(
            owner="k-fire",
            name="mv",
            topic="topic-a",
            target_kind="tool",
            target_name="t",
            runs_as="k-fire",
            runs_as_fingerprint="fp-fire",
        )
    )

    await asyncio.gather(
        manager.register(
            HookParams(
                owner="k-fire",
                name="mv",
                topic="topic-b",
                target_kind="tool",
                target_name="t",
                runs_as="k-fire",
                runs_as_fingerprint="fp-fire",
            )
        ),
        manager.register(
            HookParams(
                owner="k-fire",
                name="mv",
                topic="topic-c",
                target_kind="tool",
                target_name="t",
                runs_as="k-fire",
                runs_as_fingerprint="fp-fire",
            )
        ),
    )

    # Three registers, one eval each — the move is funnelled through a single eval.
    assert eval_calls == 3

    topics_holding_mv = [
        key.split("hooks:topic:", 1)[1]
        for key, fields in fake_redis._hashes.items()
        if key.startswith("hooks:topic:") and "mv" in fields
    ]
    assert len(topics_holding_mv) == 1
    # The name->topic map agrees with the single surviving topic hash.
    assert fake_redis._hashes["hooks:name_trigger_map"]["mv"] == topics_holding_mv[0]


async def test_replay_claim_accepts_first_and_answers_a_replay_already_seen(lua_redis):
    # First accept of a (topic, key) wins; a replay of the same pair keeps nothing.
    manager = RedisHooksManager(HooksSettings())
    assert await replay_claim_status(manager, "events", "github:d-1", 300) == "accepted"
    assert await replay_claim_status(manager, "events", "github:d-1", 300) == "already_seen"
    # A different id (same topic) is a distinct delivery — never dropped.
    assert await replay_claim_status(manager, "events", "github:d-2", 300) == "accepted"
    # Same id, different topic — distinct door, distinct delivery.
    assert await replay_claim_status(manager, "other", "github:d-1", 300) == "accepted"


async def test_an_already_seen_delivery_keeps_no_runs(lua_redis):
    manager = RedisHooksManager(HooksSettings())
    await manager.register(
        HookParams(
            owner="k-fire",
            name="a",
            topic="events",
            target_kind="tool",
            target_name="x",
            runs_as="k-fire",
            runs_as_fingerprint="fp-fire",
        )
    )
    first = await manager.on_event("events", {}, replay_claim=ReplayClaim("d-1", 300))
    replay = await manager.on_event("events", {}, replay_claim=ReplayClaim("d-1", 300))
    assert first.status == "accepted"
    assert len(first.run_ids) == 1
    assert replay.status == "already_seen"
    assert replay.run_ids == ()
    page = await manager.list_hook_runs(None, 50, None)
    assert [run.id for run in page.items] == list(first.run_ids)


async def test_replay_claim_sets_its_ttl_in_the_accept_step(lua_redis):
    # The accept writes the seen key WITH its expiry: never a permanent key.
    manager = RedisHooksManager(HooksSettings())
    assert await replay_claim_status(manager, "events", "github:d-1", 300) == "accepted"
    key = manager.settings.webhook_seen_key("events", "github:d-1")
    ttl = await lua_redis.ttl(key)
    assert 0 < ttl <= 300


async def test_list_hooks_skips_orphaned_map_entry(monkeypatch, fake_redis):
    # The name->topic map references a hook whose hash entry is gone (e.g. it
    # expired): list_hooks must skip the orphan rather than emit a null hook.
    manager = _manager(monkeypatch, fake_redis)
    await manager.register(
        HookParams(
            owner="k-fire",
            name="live",
            topic="t",
            target_kind="tool",
            target_name="x",
            runs_as="k-fire",
            runs_as_fingerprint="fp-fire",
        )
    )
    await manager.register(
        HookParams(
            owner="k-fire",
            name="orphan",
            topic="t",
            target_kind="tool",
            target_name="y",
            runs_as="k-fire",
            runs_as_fingerprint="fp-fire",
        )
    )
    # Drop only the hook hash field, leaving the map entry behind.
    del fake_redis._hashes["hooks:topic:t"]["orphan"]

    listed = await manager.list_hooks()
    assert set(listed.keys()) == {"live"}
