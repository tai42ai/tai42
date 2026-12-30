"""The operator doors over kept hook runs: list, retry and discard."""

from __future__ import annotations

from collections.abc import Collection

import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient
from tai42_contract.tools import TOOL_EXTRA_IDEMPOTENCY_KEY
from tests._deep_json import deepest_json_array

from tai42_skeleton.hooks.trigger_links import TriggerLinkRecord
from tai42_skeleton.operations.errors import BadRequestError, ConflictError, NotFoundError
from tai42_skeleton.ownership import check as check_module
from tai42_skeleton.routers import hooks as hooks_router

from ..._fakes.caller_identity import bound_caller_identity
from ..._fakes.ownership_check import set_ownership_gate
from .conftest import all_runs, fail_times, held_run, hook, operator

_VIEW_FIELDS = {
    "id",
    "topic",
    "hook",
    "status",
    "attempts",
    "next_attempt_at",
    "acted",
    "acted_ids",
    "claim_intent",
    "last_error",
    "last_error_kind",
    "created_at",
    "failed_at",
}


async def _failed_after_start(manager, world, hook_runs) -> str:
    """Accept one event whose hook starts a tool that fails; the run is held failed with ``acted=start``."""
    world.tools.behave["probe"] = fail_times(1, lambda: RuntimeError("tool down"))
    [run_id] = (await manager.on_event("t", {"n": 1})).run_ids
    await hook_runs.drain()
    return run_id


async def test_list_filters_pages_and_never_shows_the_payload(backend, world, hook_runs, clock, monkeypatch) -> None:
    manager = hook_runs.use(backend.manager())
    await manager.register(hook("a"))
    failed_id = await _failed_after_start(manager, world, hook_runs)
    hook_runs.off_serving_loop()
    pending = []
    for i in range(3):
        # Each accept is due a second after the one before, so the soonest-due order is the accept order.
        clock.advance(1)
        pending.append((await manager.on_event("t", {"n": i})).run_ids[0])
    ops = operator(monkeypatch, manager)

    everything = await ops.list_hook_runs()
    assert (everything["outstanding"], everything["failed"]) == (3, 1)
    assert [item["id"] for item in everything["items"]] == [*pending, failed_id]
    for item in everything["items"]:
        assert set(item) == _VIEW_FIELDS
    failed = (await ops.list_hook_runs(status="failed"))["items"]
    assert [(item["id"], item["acted"], item["acted_ids"]) for item in failed] == [(failed_id, "start", [])]
    assert failed[0]["last_error"] is not None
    assert "tool down" in failed[0]["last_error"]

    first = await ops.list_hook_runs(status="outstanding", page_size=2)
    assert [item["id"] for item in first["items"]] == pending[:2]
    rest = await ops.list_hook_runs(status="outstanding", page_size=2, cursor=first["next_cursor"])
    assert [item["id"] for item in rest["items"]] == pending[2:]
    assert rest["next_cursor"] is None


async def test_an_event_too_deep_to_be_read_back_is_refused_at_each_door_and_the_list_still_answers(
    memory_backend, world, hook_runs, monkeypatch
) -> None:
    manager = hook_runs.use(memory_backend.manager())
    await manager.register(hook("a"))
    hook_runs.off_serving_loop()
    kept = (await manager.on_event("t", {"n": 1})).run_ids[0]

    async def link_of(token: str) -> TriggerLinkRecord:
        return TriggerLinkRecord(
            owner="deployment",
            name="l1",
            created_at="2026-01-01T00:00:00+00:00",
            topic="t",
            runs_as=None,
            runs_as_fingerprint=None,
            require_api_key=False,
        )

    monkeypatch.setattr(hooks_router, "get_hooks_manager", lambda: manager)
    monkeypatch.setattr(hooks_router, "resolve_trigger_token", link_of)
    client = TestClient(
        Starlette(
            routes=[
                Route("/universal_webhook/{topic}", hooks_router.universal_webhook, methods=["POST"]),
                Route("/trigger/{token}", hooks_router.trigger_link, methods=["POST"]),
            ]
        )
    )
    for door in ("/universal_webhook/t", "/trigger/tok"):
        response = client.post(door, content=deepest_json_array(), headers={"Content-Type": "application/json"})
        assert response.status_code == 400
        assert "cannot be stored and read back" in response.json()["error"]

    listed = await operator(monkeypatch, manager).list_hook_runs()
    assert [item["id"] for item in listed["items"]] == [kept]


async def test_a_run_listed_ahead_between_pages_repeats_no_run_and_skips_none(
    backend, world, hook_runs, clock, monkeypatch
) -> None:
    manager = hook_runs.use(backend.manager())
    await manager.register(hook("a"))
    failed = []
    for _ in range(3):
        clock.advance(1)
        failed.append(await _failed_after_start(manager, world, hook_runs))
    ops = operator(monkeypatch, manager)
    first = await ops.list_hook_runs(status="failed", page_size=2)
    clock.advance(1)
    await _failed_after_start(manager, world, hook_runs)
    second = await ops.list_hook_runs(status="failed", page_size=2, cursor=first["next_cursor"])
    assert [item["id"] for item in first["items"]] == [failed[2], failed[1]]
    assert [item["id"] for item in second["items"]] == [failed[0]]
    assert second["next_cursor"] is None


async def test_a_listing_of_both_sections_walks_from_the_outstanding_into_the_failed(
    backend, world, hook_runs, clock, monkeypatch
) -> None:
    manager = hook_runs.use(backend.manager())
    await manager.register(hook("a"))
    failed_id = await _failed_after_start(manager, world, hook_runs)
    hook_runs.off_serving_loop()
    clock.advance(1)
    pending_id = (await manager.on_event("t", {"n": 1})).run_ids[0]
    ops = operator(monkeypatch, manager)
    first = await ops.list_hook_runs(page_size=1)
    second = await ops.list_hook_runs(page_size=1, cursor=first["next_cursor"])
    assert [item["id"] for item in first["items"] + second["items"]] == [pending_id, failed_id]
    assert second["next_cursor"] is None


async def test_a_cursor_of_the_other_section_is_refused(backend, world, hook_runs, clock, monkeypatch) -> None:
    manager = hook_runs.use(backend.manager())
    await manager.register(hook("a"))
    hook_runs.off_serving_loop()
    for i in range(2):
        clock.advance(1)
        await manager.on_event("t", {"n": i})
    ops = operator(monkeypatch, manager)
    outstanding = await ops.list_hook_runs(status="outstanding", page_size=1)
    with pytest.raises(BadRequestError) as refused:
        await ops.list_hook_runs(status="failed", cursor=outstanding["next_cursor"])
    assert refused.value.status == 400
    assert str(refused.value) == "'cursor' is malformed; use only a next_cursor a prior page returned"


async def test_a_page_size_below_one_is_refused_as_every_paged_door_does(
    backend, world, hook_runs, monkeypatch
) -> None:
    ops = operator(monkeypatch, hook_runs.use(backend.manager()))
    with pytest.raises(BadRequestError, match=r"^page_size must be >= 1, got page_size=0$"):
        await ops.list_hook_runs(page_size=0)


async def test_a_page_size_above_the_cap_is_capped_never_refused(backend, world, hook_runs, clock, monkeypatch) -> None:
    manager = hook_runs.use(backend.manager())
    await manager.register(hook("a"))
    hook_runs.off_serving_loop()
    for i in range(201):
        clock.advance(1)
        await manager.on_event("t", {"n": i})
    ops = operator(monkeypatch, manager)
    page = await ops.list_hook_runs(page_size=1000)
    assert len(page["items"]) == 200
    assert page["next_cursor"] is not None


async def test_list_refuses_a_malformed_cursor_as_every_paged_door_does(backend, world, hook_runs, monkeypatch) -> None:
    ops = operator(monkeypatch, hook_runs.use(backend.manager()))
    with pytest.raises(BadRequestError, match=r"^'cursor' is malformed; use only a next_cursor a prior page returned$"):
        await ops.list_hook_runs(cursor="not-a-cursor")


async def test_retry_of_a_started_run_replays_the_start_with_its_id(backend, world, hook_runs, monkeypatch) -> None:
    manager = hook_runs.use(backend.manager())
    await manager.register(hook("a"))
    run_id = await _failed_after_start(manager, world, hook_runs)
    ops = operator(monkeypatch, manager)

    view = await ops.retry_hook_run(run_id)
    assert (view["id"], view["status"], view["acted"]) == (run_id, "running", "start")
    await hook_runs.drain()

    assert [call.extras[TOOL_EXTRA_IDEMPOTENCY_KEY] for call in world.tools.calls] == [run_id, run_id]
    assert await all_runs(manager) == []


async def test_retry_of_a_run_that_had_not_acted_runs_the_hook_again(backend, world, hook_runs, monkeypatch) -> None:
    manager = hook_runs.use(backend.manager())
    await manager.register(hook("a"))
    hook_runs.off_serving_loop()
    [run_id] = (await manager.on_event("t", {"n": 1})).run_ids
    await manager.unregister("a")
    hook_runs.back_on_serving_loop()
    from tai42_skeleton.hooks.runs.sweep import sweep_tick

    await sweep_tick()
    await hook_runs.drain()
    assert (await held_run(manager, run_id)).last_error_kind == "not_found"

    await manager.register(hook("a"))
    await operator(monkeypatch, manager).retry_hook_run(run_id)
    await hook_runs.drain()

    assert len(world.tools.calls) == 1
    assert len(world.interactions.parked_reads) == 1
    assert await all_runs(manager) == []


async def test_retry_and_discard_refuse_an_unknown_or_unfailed_run(backend, world, hook_runs, monkeypatch) -> None:
    manager = hook_runs.use(backend.manager())
    await manager.register(hook("a"))
    hook_runs.off_serving_loop()
    [run_id] = (await manager.on_event("t", {"n": 1})).run_ids
    ops = operator(monkeypatch, manager)

    with pytest.raises(ConflictError, match="is not failed"):
        await ops.retry_hook_run(run_id)
    with pytest.raises(ConflictError, match="is not failed"):
        await ops.discard_hook_run(run_id)
    with pytest.raises(NotFoundError, match="no hook run nope"):
        await ops.retry_hook_run("nope")
    with pytest.raises(NotFoundError, match="no hook run nope"):
        await ops.discard_hook_run("nope")
    assert (await held_run(manager, run_id)).status == "pending"


async def test_discard_deletes_a_failed_run_for_good(backend, world, hook_runs, monkeypatch) -> None:
    manager = hook_runs.use(backend.manager())
    await manager.register(hook("a"))
    run_id = await _failed_after_start(manager, world, hook_runs)
    ops = operator(monkeypatch, manager)

    assert await ops.discard_hook_run(run_id) == {"discarded": run_id}

    assert await all_runs(manager) == []
    with pytest.raises(NotFoundError):
        await ops.discard_hook_run(run_id)
    assert len(world.tools.calls) == 1


# -- the runs of a hook the caller may not reach -----------------------------------------


@pytest.fixture
def two_owners(monkeypatch: pytest.MonkeyPatch) -> None:
    """The ownership rule on; every role reads the hooks."""

    async def _readable(tags: Collection[str]) -> frozenset[str]:
        return frozenset(tags)

    set_ownership_gate(monkeypatch, enable=True)
    monkeypatch.setattr(check_module, "readable_feature_tags", _readable)


async def _failed_run_each(manager, world, hook_runs, clock) -> dict[str, str]:
    """One failed run each of alice's hook, bob's private one, bob's shared one and one since removed, in that order."""
    world.tools.behave["probe"] = fail_times(4, lambda: RuntimeError("tool down"))
    await manager.register(hook("mine", topic="mine", owner="alice"))
    await manager.register(hook("private", topic="private", owner="bob"))
    await manager.register(hook("shared", topic="shared", owner="bob", visibility="shared", shared_with=["alice"]))
    await manager.register(hook("removed", topic="removed", owner="bob"))
    ids = {}
    for name in ("mine", "private", "shared", "removed"):
        clock.advance(1)
        [ids[name]] = (await manager.on_event(name, {"n": 1})).run_ids
        await hook_runs.drain()
    await manager.unregister("removed")
    return ids


@pytest.mark.usefixtures("two_owners")
async def test_the_runs_of_a_hook_out_of_the_caller_s_reach_are_neither_listed_nor_counted(
    backend, world, hook_runs, clock, monkeypatch
) -> None:
    manager = hook_runs.use(backend.manager())
    ids = await _failed_run_each(manager, world, hook_runs, clock)
    hook_runs.off_serving_loop()
    await manager.on_event("private", {"n": 2})
    [pending] = (await manager.on_event("mine", {"n": 2})).run_ids
    ops = operator(monkeypatch, manager)

    with bound_caller_identity("k-alice", owner="alice"):
        page = await ops.list_hook_runs()
    assert [item["id"] for item in page["items"]] == [pending, ids["removed"], ids["shared"], ids["mine"]]
    assert (page["outstanding"], page["failed"], page["next_cursor"]) == (1, 3, None)

    with bound_caller_identity("k-bob", owner="bob"):
        page = await ops.list_hook_runs(status="failed")
    assert [item["id"] for item in page["items"]] == [ids["removed"], ids["shared"], ids["private"]]
    assert (page["outstanding"], page["failed"]) == (1, 3)


@pytest.mark.usefixtures("two_owners")
async def test_a_page_past_runs_out_of_reach_is_full_and_its_cursor_goes_on(
    backend, world, hook_runs, clock, monkeypatch
) -> None:
    manager = hook_runs.use(backend.manager())
    await manager.register(hook("mine", topic="mine", owner="alice"))
    await manager.register(hook("private", topic="private", owner="bob"))
    hook_runs.off_serving_loop()
    mine = []
    for _ in range(3):
        for _ in range(4):
            clock.advance(1)
            await manager.on_event("private", {"n": 1})
        clock.advance(1)
        mine += (await manager.on_event("mine", {"n": 1})).run_ids
    ops = operator(monkeypatch, manager)

    with bound_caller_identity("k-alice", owner="alice"):
        first = await ops.list_hook_runs(page_size=2)
        second = await ops.list_hook_runs(page_size=2, cursor=first["next_cursor"])
    assert [item["id"] for item in first["items"]] == mine[:2]
    assert [item["id"] for item in second["items"]] == mine[2:]
    assert second["next_cursor"] is None


@pytest.mark.usefixtures("two_owners")
async def test_a_run_of_a_hook_out_of_the_caller_s_reach_is_not_there_to_retry_or_discard(
    backend, world, hook_runs, clock, monkeypatch
) -> None:
    manager = hook_runs.use(backend.manager())
    ids = await _failed_run_each(manager, world, hook_runs, clock)
    ops = operator(monkeypatch, manager)

    with bound_caller_identity("k-alice", owner="alice"):
        for act in (ops.retry_hook_run, ops.discard_hook_run):
            with pytest.raises(NotFoundError, match=f"^no hook run {ids['private']}$"):
                await act(ids["private"])
        assert (await held_run(manager, ids["private"])).status == "failed"
        for name in ("mine", "shared", "removed"):
            assert await ops.discard_hook_run(ids[name]) == {"discarded": ids[name]}
    with bound_caller_identity("k-bob", owner="bob"):
        assert (await ops.retry_hook_run(ids["private"]))["status"] == "running"
        await hook_runs.drain()
        assert await ops.discard_hook_run(ids["private"]) == {"discarded": ids["private"]}
    assert await all_runs(manager) == []
